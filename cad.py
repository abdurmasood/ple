# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Reports what is inside a CAD drawing or a building model (issue 4).

The agent's `inspect_cad` tool (task-tools.ts) posts to the relay route
`tools/cad`. The harness copies the file out of the task's container
(`gate.Gate.fetch`) and opens it with its own packages:

- a DXF drawing with ezdxf: units, extents, layers, entity counts, blocks, and
  every text and dimension with its position; with `geometry`, every entity's
  coordinates;
- an IFC model with ifcopenshell: units, the spatial structure, element counts,
  and each element with its type, storey, material and property sets;
- a FreeCAD file (.FCStd, a zip) with plain Python: the document's properties,
  each object with its properties, spreadsheet cells and sketch dimensions, and
  the extent of its shapes.

The report comes in parts, as `documents.render` shows them, so a call returns
at most `documents.MAX_CHARS` characters and says how to ask for the rest. The
packages are imported only when a file needs them. Nothing is written in the
task's container.
"""

from __future__ import annotations

import asyncio
import collections
import io
import math
import posixpath
import re
import zipfile
from typing import Any
from xml.etree import ElementTree

import documents
import gate
import installed

# $INSUNITS codes.
UNITS = {
    0: "unitless", 1: "inches", 2: "feet", 3: "miles", 4: "millimetres",
    5: "centimetres", 6: "metres", 7: "kilometres", 8: "microinches",
    9: "mils", 10: "yards", 11: "angstroms", 12: "nanometres", 13: "microns",
    14: "decimetres", 15: "decametres", 16: "hectometres", 17: "gigametres",
    18: "astronomical units", 19: "light years", 20: "parsecs",
    21: "US survey feet",
}
DIMENSIONS = {
    0: "linear", 1: "aligned", 2: "angular", 3: "diameter", 4: "radius",
    5: "angular 3-point", 6: "ordinate",
}
# Sketcher constraint types that hold a dimension, and what the value is in.
SKETCH = {
    6: ("distance", "mm"), 7: ("horizontal distance", "mm"),
    8: ("vertical distance", "mm"), 9: ("angle", "rad"), 11: ("radius", "mm"),
    18: ("diameter", "mm"),
}
SUPPORTED = "DXF (.dxf), IFC (.ifc, .ifczip) and FreeCAD (.FCStd) files"
# FreeCAD document properties that say nothing about the design.
NOISE = frozenset(
    "FileName TransientDir Uid ShowHidden UseHasher UnitSystem License"
    " LicenseURL TipName".split()
)


def _n(value: Any) -> str:
  """A number with at most 4 decimals and no trailing zeros."""
  try:
    number = float(value)
  except (TypeError, ValueError):
    return str(value)
  if math.isnan(number) or math.isinf(number):
    return str(number)
  text = f"{number:.4f}".rstrip("0").rstrip(".")
  return "0" if text in ("-0", "") else text


def _xy(point: Any) -> str:
  """A point as `(x, y)`, with z when it is not 0."""
  try:
    x, y, z = (list(point) + [0, 0, 0])[:3]
  except TypeError:
    return str(point)
  return f"({_n(x)}, {_n(y)}{', ' + _n(z) if abs(float(z)) > 1e-9 else ''})"


def _count(counter: collections.Counter, limit: int = 60) -> str:
  items = counter.most_common()
  text = ", ".join(f"{name} {n}" for name, n in items[:limit])
  return text + (f" and {len(items) - limit} more" if len(items) > limit else "")


# DXF.


def _text_of(entity) -> str:
  """The plain text of a TEXT, MTEXT or ATTRIB, without format codes."""
  try:
    text = entity.plain_text()
  except Exception:  # pylint: disable=broad-exception-caught
    text = entity.dxf.get("text", "")
  return " / ".join(t.strip() for t in str(text).splitlines() if t.strip())


def _where(entity) -> Any:
  for name in ("insert", "align_point", "location", "defpoint", "center"):
    if entity.dxf.hasattr(name):
      return entity.dxf.get(name)
  return None


def _shape(entity) -> str:
  """One entity's geometry, in drawing units."""
  kind, dxf = entity.dxftype(), entity.dxf
  try:
    if kind == "LINE":
      start, end = dxf.start, dxf.end
      return f"{_xy(start)} -> {_xy(end)}, length {_n((end - start).magnitude)}"
    if kind == "CIRCLE":
      return f"centre {_xy(dxf.center)}, radius {_n(dxf.radius)}"
    if kind == "ARC":
      return (
          f"centre {_xy(dxf.center)}, radius {_n(dxf.radius)}, from"
          f" {_n(dxf.start_angle)} to {_n(dxf.end_angle)} degrees"
      )
    if kind == "LWPOLYLINE":
      points = [(p[0], p[1]) for p in entity.get_points("xy")]
      closed = entity.closed
      length = sum(
          math.dist(points[i], points[i + 1]) for i in range(len(points) - 1)
      ) + (math.dist(points[-1], points[0]) if closed and len(points) > 1 else 0)
      area = ""
      if closed and len(points) > 2:
        twice = sum(
            points[i][0] * points[(i + 1) % len(points)][1]
            - points[(i + 1) % len(points)][0] * points[i][1]
            for i in range(len(points))
        )
        area = f", area {_n(abs(twice) / 2)}"
      bulge = any(abs(p[4]) > 1e-9 for p in entity.get_points("xyseb"))
      shown = " ".join(_xy(p) for p in points[:40])
      more = f" and {len(points) - 40} more" if len(points) > 40 else ""
      return (
          f"{'closed' if closed else 'open'}, {len(points)} points, length"
          f" {_n(length)}{' (straight segments; it has arcs)' if bulge else ''}"
          f"{area}: {shown}{more}"
      )
    if kind == "POLYLINE":
      points = [v.dxf.location for v in entity.vertices]
      shown = " ".join(_xy(p) for p in points[:40])
      return f"{'closed' if entity.is_closed else 'open'}, {len(points)} points: {shown}"
    if kind == "INSERT":
      attributes = "; ".join(
          f"{a.dxf.tag}={_text_of(a)}" for a in entity.attribs
      )
      return (
          f"block {dxf.name} at {_xy(dxf.insert)}, scale"
          f" {_n(dxf.get('xscale', 1))} x {_n(dxf.get('yscale', 1))}, rotation"
          f" {_n(dxf.get('rotation', 0))}"
          + (f"; attributes {attributes}" if attributes else "")
      )
    if kind in ("TEXT", "MTEXT", "ATTRIB"):
      return f"at {_xy(_where(entity))}: {_text_of(entity)}"
    if kind == "DIMENSION":
      return _dimension(entity)
    if kind == "POINT":
      return _xy(dxf.location)
    if kind == "ELLIPSE":
      return (
          f"centre {_xy(dxf.center)}, major axis {_xy(dxf.major_axis)}, ratio"
          f" {_n(dxf.ratio)}"
      )
    if kind == "SPLINE":
      return f"{len(entity.control_points)} control points, {len(entity.fit_points)} fit points"
    if kind == "HATCH":
      return f"pattern {dxf.get('pattern_name', '')}, {len(entity.paths)} boundary paths"
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return f"(its geometry could not be read: {type(exc).__name__})"
  where = _where(entity)
  return f"at {_xy(where)}" if where is not None else ""


def _dimension(entity) -> str:
  dxf = entity.dxf
  kind = DIMENSIONS.get(dxf.get("dimtype", 0) & 7, "dimension")
  try:
    value = _n(entity.get_measurement())
  except Exception:  # pylint: disable=broad-exception-caught
    value = "?"
  if kind.startswith("angular"):
    value += " degrees"
  text = dxf.get("text", "")
  shown = "" if text in ("", "<>") else f', shown as "{text}"'
  return f"{kind} {value}{shown}, at {_xy(dxf.get('defpoint'))}"


def _dxf(data: bytes, layer: str | None, kind: str | None, geometry: bool) -> str:
  """The report on a DXF drawing."""
  try:
    import ezdxf  # pylint: disable=g-import-not-at-top
    from ezdxf import bbox, recover  # pylint: disable=g-import-not-at-top
  except ImportError:
    raise documents.Unreadable("the harness has no DXF reader (ezdxf)") from None
  try:
    doc, auditor = recover.read(io.BytesIO(data))
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise documents.Unreadable(
        f"it does not open as a DXF drawing ({type(exc).__name__}: {exc})"[:300]
    ) from None
  units = doc.header.get("$INSUNITS", 0)
  lines = [
      f"DXF drawing, {doc.acad_release} ({doc.dxfversion}), units:"
      f" {UNITS.get(units, f'code {units}')}"
  ]
  try:
    box = bbox.extents(doc.modelspace(), fast=True)
    if box.has_data:
      lines.append(
          f"Extents of the model: {_xy(box.extmin)} to {_xy(box.extmax)}"
          f" (size {_n(box.size.x)} x {_n(box.size.y)})"
      )
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  if auditor.has_errors:
    lines.append(f"(the file had {len(auditor.errors)} structure errors; ezdxf repaired them)")
  layouts = [doc.modelspace()] + [l for l in doc.layouts if l.name != "Model"]
  wanted_layer = (layer or "").strip().lower()
  wanted_kind = (kind or "").strip().upper()

  def chosen(entity) -> bool:
    return (not wanted_layer or entity.dxf.get("layer", "0").lower() == wanted_layer) and (
        not wanted_kind or entity.dxftype() == wanted_kind
    )

  by_layer: collections.Counter = collections.Counter()
  inserts: collections.Counter = collections.Counter()
  texts, dims, shapes = [], [], []
  counts = []
  for layout in layouts:
    kinds: collections.Counter = collections.Counter()
    for entity in layout:
      kinds[entity.dxftype()] += 1
      by_layer[entity.dxf.get("layer", "0")] += 1
      if entity.dxftype() == "INSERT":
        inserts[entity.dxf.name] += 1
      if not chosen(entity):
        continue
      where = "" if layout.name == "Model" else f" {{{layout.name}}}"
      tag = f"[{entity.dxf.get('layer', '0')}]{where}"
      kind_now = entity.dxftype()
      if kind_now in ("TEXT", "MTEXT"):
        point = _where(entity)
        texts.append((layout.name != "Model", point, f"{_xy(point)} {tag} {_text_of(entity)}"))
      elif kind_now == "INSERT":
        for attrib in entity.attribs:
          point = attrib.dxf.get("insert")
          texts.append((
              layout.name != "Model", point,
              f"{_xy(point)} {tag} {entity.dxf.name}.{attrib.dxf.tag} = {_text_of(attrib)}",
          ))
      elif kind_now == "DIMENSION":
        dims.append(f"{tag} {_dimension(entity)}")
      if geometry:
        shapes.append(f"{kind_now} {tag} {_shape(entity)}")
    counts.append(f"{layout.name}: {_count(kinds) or 'empty'}")
  lines.append("Entities: " + " | ".join(counts))
  layer_lines = []
  for item in doc.layers:
    state = []
    if item.is_off():
      state.append("off")
    if item.is_frozen():
      state.append("frozen")
    name = item.dxf.name
    layer_lines.append(
        f"{name} {by_layer.get(name, 0)}" + (f" ({', '.join(state)})" if state else "")
    )
  lines.append(f"Layers ({len(layer_lines)}, with their entity counts): " + ", ".join(layer_lines))
  if inserts:
    lines.append(f"Blocks placed: {_count(inserts)}")
  if wanted_layer or wanted_kind:
    lines.append(
        "Shown below: only entities"
        + (f" on layer {layer}" if wanted_layer else "")
        + (f" of type {wanted_kind}" if wanted_kind else "")
    )

  def reading_order(item):
    paper, point, _ = item
    try:
      return (paper, -float(point[1]), float(point[0]))
    except (TypeError, IndexError, ValueError):
      return (paper, 0.0, 0.0)

  lines += ["", f"Texts ({len(texts)}, top to bottom, then left to right; position, [layer]):"]
  lines += [t for _, _, t in sorted(texts, key=reading_order)] or ["(none)"]
  lines += ["", f"Dimensions ({len(dims)}):"] + (dims or ["(none)"])
  if geometry:
    lines += ["", f"Entities ({len(shapes)}, in drawing order):"] + (shapes or ["(none)"])
  else:
    lines += [
        "",
        "For every entity's coordinates, call again with geometry: true, and"
        " narrow it with layer or type.",
    ]
  return "\n".join(lines)


# IFC.


def _ifc_value(value: Any) -> str:
  if isinstance(value, float):
    return _n(value)
  if isinstance(value, (list, tuple)):
    return "[" + ", ".join(_ifc_value(v) for v in value[:12]) + (", ..." if len(value) > 12 else "") + "]"
  return str(value)


def _material_names(material: Any) -> list[str]:
  """The names of an element's materials, whatever IFC structure holds them."""
  if material is None:
    return []
  for usage, attr in (("IfcMaterialLayerSetUsage", "ForLayerSet"),
                      ("IfcMaterialProfileSetUsage", "ForProfileSet")):
    if material.is_a(usage):
      material = getattr(material, attr, None)
      if material is None:
        return []
  names = []
  if material.is_a("IfcMaterial"):
    names.append(material.Name)
  for attr in ("MaterialLayers", "MaterialProfiles", "MaterialConstituents"):
    for part in getattr(material, attr, None) or ():
      names.append(getattr(getattr(part, "Material", None), "Name", None))
  for part in getattr(material, "Materials", None) or ():  # IfcMaterialList
    names.append(getattr(part, "Name", None))
  return [n for n in dict.fromkeys(names) if n]


def _ifc(data: bytes, kind: str | None) -> str:
  """The report on an IFC model."""
  try:
    import ifcopenshell  # pylint: disable=g-import-not-at-top
    import ifcopenshell.util.element as element_util  # pylint: disable=g-import-not-at-top
  except ImportError:
    raise documents.Unreadable("the harness has no IFC reader (ifcopenshell)") from None
  if data[:2] == b"PK":  # .ifczip
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
      names = [n for n in zf.namelist() if n.lower().endswith(".ifc")]
      if not names:
        raise documents.Unreadable("the zip holds no .ifc file")
      data = zf.read(names[0])
  try:
    model = ifcopenshell.file.from_string(data.decode("utf-8", errors="replace"))
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise documents.Unreadable(
        f"it does not open as an IFC model ({type(exc).__name__}: {exc})"[:300]
    ) from None
  lines = [f"IFC model, schema {model.schema}"]
  try:
    system = model.header.file_name.originating_system
    if system:
      lines[0] += f", made with {system}"
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  units = []
  for unit in model.by_type("IfcNamedUnit"):
    name = getattr(unit, "Name", "")
    prefix = getattr(unit, "Prefix", None) or ""
    what = str(unit.UnitType).lower().removesuffix("unit")
    units.append(f"{what}: {prefix.lower()}{str(name).lower()}".replace("_", " "))
  if units:
    lines.append("Units: " + ", ".join(sorted(set(units))))
  for cls in ("IfcProject", "IfcSite", "IfcBuilding"):
    for item in model.by_type(cls):
      lines.append(f"{cls[3:]}: {item.Name or '(no name)'}" + (
          f" - {item.LongName}" if getattr(item, "LongName", None) else ""
      ))
  storeys = sorted(
      model.by_type("IfcBuildingStorey"), key=lambda s: s.Elevation or 0.0
  )
  if storeys:
    lines.append("Storeys: " + ", ".join(
        f"{s.Name or '(no name)'} (elevation {_n(s.Elevation) if s.Elevation is not None else '?'})"
        for s in storeys
    ))
  for item in model.by_type("IfcGrid"):
    axes = [
        a.AxisTag for group in (item.UAxes or (), item.VAxes or ()) for a in group
    ]
    lines.append(f"Grid {item.Name or ''}: axes {', '.join(str(a) for a in axes)}")
  products = collections.Counter(p.is_a() for p in model.by_type("IfcProduct"))
  lines.append(f"Products: {_count(products)}")
  materials = sorted({m.Name for m in model.by_type("IfcMaterial") if m.Name})
  if materials:
    lines.append("Materials: " + ", ".join(materials[:60]))
  wanted = (kind or "").strip()
  if wanted:
    if not wanted.lower().startswith("ifc"):
      wanted = "Ifc" + wanted
    try:
      items = model.by_type(wanted)
    except Exception:  # pylint: disable=broad-exception-caught
      raise ValueError(
          f'"{kind}" is not an IFC class; the model holds {", ".join(sorted(products))}'
      ) from None
    try:  # the class's own spelling, e.g. IfcWall for "wall"
      wanted = ifcopenshell.ifcopenshell_wrapper.schema_by_name(
          model.schema
      ).declaration_by_name(wanted).name()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  else:
    items = [
        e for e in model.by_type("IfcElement") if not e.is_a("IfcOpeningElement")
    ] + list(model.by_type("IfcSpace"))
  items = sorted(items, key=lambda e: (e.is_a(), str(getattr(e, "Name", "") or ""), e.id()))
  lines += ["", f"Elements ({len(items)}{', all of type ' + wanted if wanted else ''}; openings left out unless asked for):"]
  for item in items:
    head = f'{item.is_a()} "{getattr(item, "Name", None) or ""}" #{item.id()}'
    extra = []
    for attr in ("ObjectType", "Tag", "PredefinedType"):
      value = getattr(item, attr, None)
      if value:
        extra.append(f"{attr} {value}")
    try:
      kind_of = element_util.get_type(item)
      if kind_of is not None:
        extra.append(f"type {kind_of.Name}")
      container = element_util.get_container(item)
      if container is not None:
        extra.append(f"in {container.Name}")
      names = _material_names(element_util.get_material(item))
      if names:
        extra.append("material " + "/".join(names))
      psets = element_util.get_psets(item)
    except Exception:  # pylint: disable=broad-exception-caught
      psets = {}
    lines.append(head + (f": {', '.join(extra)}" if extra else ""))
    for name, values in psets.items():
      shown = ", ".join(
          f"{key}={_ifc_value(value)}" for key, value in values.items()
          if key != "id" and value not in (None, "")
      )
      if shown:
        lines.append(f"  {name}: {shown}")
  return "\n".join(lines)


# FreeCAD.


def _local(tag: str) -> str:
  return tag.rsplit("}", 1)[-1]


def _fc_value(prop) -> str:
  """A FreeCAD property's value, from its XML element."""
  child = next(iter(prop), None)
  if child is None:
    return ""
  name = _local(child.tag)
  if name in ("String", "Float", "Integer", "Bool", "Uuid", "Link", "Path"):
    value = child.get("value", "")
    return _n(value) if name == "Float" else value
  if name == "PropertyPlacement":
    position = f"({_n(child.get('Px'))}, {_n(child.get('Py'))}, {_n(child.get('Pz'))})"
    angle = float(child.get("A") or 0)
    if abs(angle) < 1e-12:
      return f"at {position}"
    axis = f"({_n(child.get('Ox'))}, {_n(child.get('Oy'))}, {_n(child.get('Oz'))})"
    return f"at {position}, rotated {_n(math.degrees(angle))} degrees about {axis}"
  if name == "PropertyVector":
    return f"({_n(child.get('valueX'))}, {_n(child.get('valueY'))}, {_n(child.get('valueZ'))})"
  if name == "LinkList":
    return ", ".join(l.get("value", "") for l in child if l.get("value"))
  if name == "StringList":
    return " | ".join(s.get("value", "") for s in child)
  if name == "Part":
    return f"shape {child.get('file', '')}"
  return ""


def _brep_extent(text: str) -> str:
  """The extent of a BREP shape's vertices, when no placement moves them."""
  # Locations: type 1 is a 3 x 4 matrix; anything but the identity moves parts.
  section = re.search(r"Locations (\d+)\n(.*?)\n(?:Curve2ds|Curves|Polygon3D|Surfaces|TShapes)", text, re.S)
  if section and int(section[1]):
    numbers = section[2].split()
    i = 0
    while i < len(numbers):
      if numbers[i] == "1":
        matrix = [float(v) for v in numbers[i + 1 : i + 13]]
        if any(abs(a - b) > 1e-9 for a, b in zip(matrix, (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0))):
          return ""  # parts are moved: the raw vertices would mislead
        i += 13
      elif numbers[i] == "2":  # a product of locations, ending in 0
        i += 1
        while i < len(numbers) and numbers[i] != "0":
          i += 2
        i += 1
      else:
        i += 1
  points = re.findall(r"\nVe\n[^\n]*\n(\S+) (\S+) (\S+)\n", text)
  if not points:
    return ""
  xs, ys, zs = zip(*((float(x), float(y), float(z)) for x, y, z in points))
  return (
      f"x {_n(min(xs))} to {_n(max(xs))}, y {_n(min(ys))} to {_n(max(ys))}, z"
      f" {_n(min(zs))} to {_n(max(zs))} (size {_n(max(xs) - min(xs))} x"
      f" {_n(max(ys) - min(ys))} x {_n(max(zs) - min(zs))}), from"
      f" {len(points)} vertices, before the object's placement"
  )


def _fcstd(data: bytes) -> str:
  """The report on a FreeCAD document."""
  try:
    zf = zipfile.ZipFile(io.BytesIO(data))
    root = ElementTree.fromstring(zf.read("Document.xml"))
  except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as exc:
    raise documents.Unreadable(f"it does not open as a FreeCAD file ({exc})") from None
  objects = root.find("Objects")
  types = {
      o.get("name"): o.get("type")
      for o in (objects if objects is not None else ())
      if _local(o.tag) == "Object"
  }
  lines = [
      f"FreeCAD document (FreeCAD {root.get('ProgramVersion', '?')}),"
      f" {len(types)} object{'s' if len(types) != 1 else ''}:"
      f" {_count(collections.Counter(types.values()))}. FreeCAD keeps lengths in"
      " millimetres and angles in degrees."
  ]
  properties = root.find("Properties")
  for prop in properties if properties is not None else ():
    if _local(prop.tag) == "Property":
      value = _fc_value(prop)
      if value and prop.get("name") not in NOISE:
        lines.append(f"{prop.get('name')}: {value}")
  data_root = root.find("ObjectData")
  for obj in data_root if data_root is not None else ():
    name = obj.get("name", "")
    lines += ["", f"{name} ({types.get(name, '?')}):"]
    props = obj.find("Properties")
    for prop in props if props is not None else ():
      if _local(prop.tag) != "Property":
        continue
      key, kind = prop.get("name", ""), prop.get("type", "")
      if key == "ExpressionEngine":
        for expression in prop.iter("Expression"):
          lines.append(f"  {expression.get('path')} = {expression.get('expression')}")
        continue
      if kind == "Spreadsheet::PropertySheet":
        cells = [
            f"{c.get('address')}={c.get('content', '')}"
            + (f" (alias {c.get('alias')})" if c.get("alias") else "")
            for c in prop.iter("Cell")
        ]
        if cells:
          lines.append("  cells: " + ", ".join(cells))
        continue
      if kind == "Sketcher::PropertyConstraintList":
        for c in prop.iter("Constrain"):
          kind_no = int(c.get("Type") or 0)
          if kind_no in SKETCH:
            what, unit = SKETCH[kind_no]
            value = float(c.get("Value") or 0)
            shown = f"{_n(math.degrees(value))} degrees" if unit == "rad" else f"{_n(value)} {unit}"
            label = c.get("Name") or ""
            lines.append(f"  constraint {label + ': ' if label else ''}{what} {shown}")
        continue
      value = _fc_value(prop)
      if not value or key == "Visibility":
        continue
      doc = prop.get("doc")
      if value.startswith("shape ") and value[6:] in zf.namelist():
        extent = _brep_extent(zf.read(value[6:]).decode("latin-1"))
        value += f"; extent {extent}" if extent else ""
      lines.append(f"  {key} = {value}" + (f"  ({doc})" if doc else ""))
  return "\n".join(lines)


def report(
    path: str,
    data: bytes,
    *,
    layer: str | None = None,
    kind: str | None = None,
    geometry: bool = False,
) -> documents.Document:
  """Opens a CAD file and returns its report, in parts.

  Args:
    path: The file's path, for its extension.
    data: The file's bytes.
    layer: DXF only: show only this layer's texts, dimensions and entities.
    kind: A DXF entity type (e.g. LWPOLYLINE) or an IFC class (e.g. IfcWall).
    geometry: DXF only: list every entity with its coordinates.

  Returns:
    The report as a `documents.Document` of parts.

  Raises:
    documents.Unreadable: If it is not a file this reads, or it is damaged.
    ValueError: If `kind` is not an IFC class.
  """
  if not data:
    raise documents.Unreadable("the file is empty")
  ext = posixpath.splitext(path.lower())[1]
  if ext == ".dxf" or (ext == "" and b"SECTION" in data[:2048]):
    return documents.text_document("DXF drawing", _dxf(data, layer, kind, geometry))
  if ext in (".ifc", ".ifczip") or data[:13] == b"ISO-10303-21;" and b"IFC" in data[:4096]:
    return documents.text_document("IFC model", _ifc(data, kind))
  if ext in (".fcstd", ".fcstd1") or (data[:2] == b"PK" and b"Document.xml" in data[:4096]):
    return documents.text_document("FreeCAD document", _fcstd(data))
  if ext == ".dwg":
    raise documents.Unreadable(
        "DWG is a closed format this cannot read; look for a DXF or a PDF of the"
        " drawing (view shows PDFs)"
    )
  raise documents.Unreadable(f"inspect_cad reads {SUPPORTED}")


def read_text(
    path: str,
    data: bytes,
    pages: str | None = None,
    layer: str | None = None,
    kind: str | None = None,
    geometry: bool = False,
) -> tuple[str, str]:
  """The asked-for parts of a CAD file's report, and a summary for the log."""
  doc = report(path, data, layer=layer, kind=kind, geometry=geometry)
  text = documents.render(path, doc, len(data), pages)
  return text, f"{doc.kind}, {doc.count} part(s), {len(text):,} characters"


def routes(checks: gate.Gate) -> dict[str, Any]:
  """The relay route of the `inspect_cad` tool, for `gate.GateRelay`."""

  async def inspect(fields: dict[str, Any]) -> dict[str, Any]:
    path = str(fields.get("path") or "").strip()
    if not path:
      return {"ok": False, "error": "give the path of the CAD file to inspect"}
    try:
      data, reason = await checks.fetch(path)
      if data is None:
        if reason.startswith(gate.TOO_LARGE):
          reason = "it is too large for the harness to copy"
        raise documents.Unreadable(reason or "there is no file there")
      text, summary = await asyncio.to_thread(
          read_text,
          path,
          data,
          fields.get("pages"),
          fields.get("layer"),
          fields.get("type"),
          bool(fields.get("geometry")),
      )
    except (documents.Unreadable, ValueError) as exc:
      await installed.log(checks.session, f"cad {path}: failed: {exc}"[:500])
      return {"ok": False, "error": f"{path}: {exc}"}
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await installed.log(
          checks.session, f"cad {path}: failed: {type(exc).__name__}: {exc}"[:500]
      )
      return {
          "ok": False,
          "error": f"{path} could not be inspected ({type(exc).__name__}: {exc})"[:500],
      }
    await installed.log(checks.session, f"cad {path}: {summary}"[:500])
    return {"ok": True, "text": text}

  return {"tools/cad": inspect}

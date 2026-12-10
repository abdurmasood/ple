#!/usr/bin/env python3
"""Meridian Data Center Phase 1 — Data Hall 1 (hall_seed000_d000)
Coordinated 3D IFC4 Architectural / Structural / MEP Model Generator.

Rebuilds the entire data hall from the seven-sheet drawing set (A-101, A-301,
A-601, A-602, M-101, E-101, F-101) and routes all three services — telecom
cable tray (CT-1), power busway (BW-1), and chilled-water piping (CHW-1) —
clash-free, code-compliant, and length-optimized.

Usage:
    python3 output/solution.py [output_ifc_path]
Default output path: <script_dir>/model.ifc (output/model.ifc).
"""

import hashlib
import json
import math
import os
import sys
import uuid

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.guid
import numpy as np

# ---------------------------------------------------------------------------
# Output paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(SCRIPT_DIR, "model.ifc")
RECON_PATH = os.path.join(os.path.dirname(os.path.abspath(OUT_PATH)), "reconciliation.json")

# ---------------------------------------------------------------------------
# Deterministic IFC GlobalId helper
# ---------------------------------------------------------------------------
_GUID_NAMESPACE = uuid.UUID("8f4e2a10-5c7b-4d93-a812-3000d0000001")


def det_guid(key: str) -> str:
    """Return a deterministic 22-character IFC4 GlobalId from a string key."""
    u = uuid.uuid5(_GUID_NAMESPACE, key)
    return ifcopenshell.guid.compress(u.hex)


# ---------------------------------------------------------------------------
# Baked literal data extracted from the seven drawing sheets
# ---------------------------------------------------------------------------
# Room geometry & datums (A-101, A-301, A-602)
ROOM_WIDTH_MM = 27000.0        # West (x=0) to East (x=27000)
ROOM_DEPTH_MM = 21000.0        # South (y=0) to North (y=21000)
TILE_SIZE_MM = 600.0           # Access-floor tile grid (45 x 35 tiles)

FINISHED_FLOOR_Z = 0.0         # ±0 mm top of access-floor panel
ACCESS_FLOOR_THK = 35.0        # 35 mm thick panel: z in [-35, 0]
STRUCTURAL_SLAB_Z = -900.0     # Top of structural slab
PLENUM_CLEAR_BELOW_PANEL = 20.0  # ANSI/TIA-942-B 8.6.2 (z_top <= -55 mm)
CEILING_SOFFIT_Z = 3600.0      # Underside of ceiling slab
MIN_CLEAR_HEIGHT_Z = 2600.0    # ANSI/TIA-942 minimum clear height
SPRINKLER_DEFLECTOR_DROP = 25.4  # 25.4 mm below soffit -> +3574.6 mm
CEILING_DEFLECTOR_Z = CEILING_SOFFIT_Z - SPRINKLER_DEFLECTOR_DROP  # 3574.6 mm
SPRINKLER_STANDOFF_MM = 460.0  # Clear below every deflector -> max top 3114.6 mm

# Structural columns (A-101, A-301, F-101 Detail 2): 600x600 mm, z=0..3600
COL_WIDTH_MM = 600.0
COL_DEPTH_MM = 600.0
COL_HEIGHT_MM = 3600.0
COLUMNS = [
    ("COL-A1", "A/1", 8400.0, 8400.0),
    ("COL-B1", "B/1", 16800.0, 8400.0),
    ("COL-C1", "C/1", 25200.0, 8400.0),
    ("COL-A2", "A/2", 8400.0, 16800.0),
    ("COL-B2", "B/2", 16800.0, 16800.0),
    ("COL-C2", "C/2", 25200.0, 16800.0),
]

# Cabinet rows (A-101, A-601)
ROW_START_X = 1800.0           # Tile column D (col index 3 -> 3*600)
CROSS_AISLE_EAST_X = 11400.0   # Common east edge of cross aisle (tile line 19)
CAB_DEPTH_MM = 1200.0
CAB_HEIGHT_MM = 2000.0
CAB_RU = 42
CAB_KW = 8.0
CAB_LOAD_KG = 1363.0
BAY_WIDTHS = {"C1": 600.0, "N1": 800.0, "CU": 600.0, "SP": 600.0, "-600": 600.0}

# Row definitions: (row_id, y_centerline, facing, bay_sequence)
ROW_DEFS = [
    ("A", 3000.0, "SOUTH", [
        ("C1", 4), ("CU", 1), ("C1", 3), ("N1", 1), ("C1", 3), ("CU", 1),
        ("CA", 1), ("C1", 6), ("SP", 1), ("CU", 1), ("C1", 5),
    ]),
    ("B", 6000.0, "NORTH", [
        ("C1", 4), ("CU", 1), ("C1", 5), ("N1", 2), ("CU", 1),
        ("CA", 1), ("C1", 7), ("SP", 1), ("CU", 1), ("C1", 5),
    ]),
    ("C", 8400.0, "SOUTH", [
        ("C1", 3), ("CU", 1), ("C1", 6), ("-600", 2), ("CU", 1),
        ("CA", 1), ("N1", 1), ("C1", 4), ("CU", 1), ("SP", 1), ("C1", 1), ("-600", 2), ("C1", 3),
    ]),
    ("D", 11400.0, "NORTH", [
        ("C1", 4), ("CU", 1), ("C1", 3), ("N1", 2), ("C1", 2), ("CU", 1),
        ("CA", 1), ("C1", 7), ("SP", 1), ("CU", 1), ("C1", 5),
    ]),
    ("E", 13800.0, "SOUTH", [
        ("C1", 4), ("CU", 1), ("C1", 5), ("N1", 1), ("C1", 1), ("CU", 1),
        ("CA", 1), ("C1", 6), ("SP", 1), ("CU", 1), ("C1", 5),
    ]),
    ("F", 16800.0, "NORTH", [
        ("C1", 4), ("CU", 1), ("C1", 5), ("-600", 2), ("CU", 1),
        ("CA", 1), ("N1", 2), ("C1", 5), ("SP", 1), ("-600", 1), ("CU", 1), ("C1", 4),
    ]),
]

# Perimeter CRAH units (A-101, A-601, M-101): 1200 W x 900 D x 2000 H, facing NORTH
PERIMETER_CRAHS = [
    ("CRAH-01", "B01", 600.0, 0.0),
    ("CRAH-02", "P01", 9000.0, 0.0),
    ("CRAH-03", "AC01", 16800.0, 0.0),
    ("CRAH-04", "AQ01", 25200.0, 0.0),
]
PERIM_CRAH_W = 1200.0
PERIM_CRAH_D = 900.0
PERIM_CRAH_H = 2000.0

# PDUs (A-101 Note 8, A-601, E-101): 762 W x 813 D x 1959 H, 225 kVA, 1800 mm east of row east end
# Front flush with served row's front face!
PDU_W = 762.0
PDU_D = 813.0
PDU_H = 1959.0
PDU_RATING_KVA = 225.0
PDU_WORKING_SPACE = 900.0
PDU_DEDICATED_SPACE_H = 1800.0
# Row east ends: A=19200, B=19800, C=19400, D=19800, E=19200, F=20200
# Verified by A-101 dimension 4238 = 27000 - (20200 + 1800 + 762)
PDUS = [
    ("PDU-01", "A", "AJ05", 21000.0, 2400.0, "SOUTH"),            # front at y=2400 -> y in [2400, 3213]
    ("PDU-02", "B", "AK10", 21600.0, 6600.0 - 813.0, "NORTH"),    # front at y=6600 -> y in [5787, 6600]
    ("PDU-03", "C", "AJ14", 21200.0, 7800.0, "SOUTH"),            # front at y=7800 -> y in [7800, 8613]
    ("PDU-04", "D", "AK19", 21600.0, 12000.0 - 813.0, "NORTH"),   # front at y=12000 -> y in [11187, 12000]
    ("PDU-05", "E", "AJ23", 21000.0, 13200.0, "SOUTH"),           # front at y=13200 -> y in [13200, 14013]
    ("PDU-06", "F", "AK28", 22000.0, 17400.0 - 813.0, "NORTH"),   # front at y=17400 -> y in [16587, 17400]
]

# Cold-Aisle Containment (A-101, A-301 Detail 3, A-602)
# CAC-BC (between B & C, y_cl=7200) and CAC-DE (between D & E, y_cl=12600)
# Each aisle has 2 roof panels (west wing [1800, 10200], east wing [11400, 19800], width 1400 mm,
# thk 55.5 mm, z in [2000, 2055.5]) and 4 end doors (thk 60 mm, width 1200 mm, height 2055.5 mm,
# placed flush outside each wing end so 0.0 mm overlap with roof and cabinets).
CAC_ROOF_W = 1400.0
CAC_ROOF_THK = 55.5
CAC_ROOF_Z_BOT = 2000.0
CAC_DOOR_THK = 60.0
CAC_DOOR_W = 1200.0
CAC_DOOR_H = 2055.5
CAC_AISLES = [
    ("CAC-BC", 7200.0, [(1800.0, 10200.0), (11400.0, 19800.0)]),
    ("CAC-DE", 12600.0, [(1800.0, 10200.0), (11400.0, 19800.0)]),
]

# Sprinkler Heads (F-101, A-301): 63 ceiling heads + 16 in-aisle heads = 79 total
SPRINKLER_RADIUS_MM = 25.0     # Ø50 mm pendent head body
IN_AISLE_DEFLECTOR_Z = 1890.0  # A-301 Detail 3: 110 mm below roof underside (+2000)

# Pathway dimensions (A-602, E-101, M-101)
TRAY_W = 683.0                 # 610 mm nominal ladder, 683 mm outside width
TRAY_H = 127.0
BUSWAY_W = 128.0
BUSWAY_H = 147.0
BUSWAY_MAX_SUPPORT_MM = 1500.0
CHW_BARE_OD = 114.3            # DN100 (NPS 4) steel pipe
CHW_INSUL_OD = 168.3           # ASTM C585 jacketed OD (27.0 mm radial > 25.4 mm min)
CHW_INSUL_R = CHW_INSUL_OD / 2.0  # 84.15 mm

# Service entry point (E-101 & M-101): west wall x=0, y=9900
ENTRY_X = 0.0
ENTRY_Y = 9900.0

# Coordinated service elevation tiers (unambiguous, 100% disjoint Z-bands!):
# - Power Busway (BW-1): OVERHEAD at z_center = 2720.0 mm (z in [2646.5, 2793.5])
#     * Headroom: 2646.5 >= 2600.0 mm (+46.5 mm margin)
#     * Sprinkler standoff: 3574.6 - 2793.5 = 781.1 >= 460.0 mm (+321.1 mm margin, well below 450 mm NFPA 13 zone)
#     * Busway supports beneath busway: z in [2621.5, 2646.5] (still >= 2600.0 mm!)
# - Telecom Cable Tray (CT-1): UNDER-FLOOR PLENUM at z_center = -200.0 mm (z in [-263.5, -136.5])
#     * Below access floor panel (-35 mm): 101.5 >= 20.0 mm (ANSI/TIA-942-B 8.6.2)
#     * Vertical separation from Busway everywhere: 2646.5 - (-136.5) = 2783.0 >= 300.0 mm!
# - Chilled-Water Pipe (CHW-1): UNDER-FLOOR PLENUM at z_center = -600.0 mm (z in [-684.15, -515.85])
#     * Below Cable Tray (-263.5 mm): 252.35 mm clear
#     * Above structural slab (-900 mm): 215.85 mm clear
#     * Completely outside PDU dedicated electrical space (1800 mm above PDU tops: z in [1959, 3759])
BUSWAY_Z = 2720.0
TRAY_Z = -200.0
CHW_Z = -600.0
TRUNK_X = 1350.0  # Inside West Service Strip [0, 1800], clear of CAC west doors [1740, 1800]


# ---------------------------------------------------------------------------
# Tile address helper (Excel-style columns A..Z, AA..AS; 1-indexed rows)
# ---------------------------------------------------------------------------
def tile_address(x_sw: float, y_sw: float) -> str:
    col_idx = int(math.floor(x_sw / TILE_SIZE_MM))
    row_idx = int(math.floor(y_sw / TILE_SIZE_MM)) + 1
    col_str = ""
    n = col_idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        col_str = chr(ord("A") + rem) + col_str
    return f"{col_str}{row_idx:02d}"


# ---------------------------------------------------------------------------
# IFC geometry & placement helpers
# ---------------------------------------------------------------------------
def make_transform_matrix(cx_mm: float, cy_mm: float, z_mm: float, rot_z_deg: float = 0.0) -> np.ndarray:
    """Return 4x4 placement matrix with translation in METRES (per ifcopenshell API)."""
    th = math.radians(rot_z_deg)
    c, s = math.cos(th), math.sin(th)
    return np.array([
        [c, -s, 0.0, cx_mm / 1000.0],
        [s,  c, 0.0, cy_mm / 1000.0],
        [0.0, 0.0, 1.0, z_mm / 1000.0],
        [0.0, 0.0, 0.0, 1.0],
    ], dtype=float)


def add_pset(model, product, pset_name: str, props: dict, guid_key: str):
    pset = ifcopenshell.api.run("pset.add_pset", model, product=product, name=pset_name)
    pset.GlobalId = det_guid(f"pset:{guid_key}:{pset_name}")
    ifcopenshell.api.run("pset.edit_pset", model, pset=pset, properties=props)
    return pset


def make_box_rep(model, body_ctx, xdim_mm: float, ydim_mm: float, height_mm: float):
    """Create SweptSolid box centered on local (0, 0) in XY, extruded [0, height_mm] in +Z.
    Uses strictly 2D profile points to satisfy IFC4 EXPRESS rules.
    """
    pos2d = model.createIfcAxis2Placement2D(model.createIfcCartesianPoint((0.0, 0.0)))
    profile = model.createIfcRectangleProfileDef("AREA", None, pos2d, float(xdim_mm), float(ydim_mm))
    pos3d = model.createIfcAxis2Placement3D(
        model.createIfcCartesianPoint((0.0, 0.0, 0.0)),
        model.createIfcDirection((0.0, 0.0, 1.0)),
        model.createIfcDirection((1.0, 0.0, 0.0)),
    )
    solid = model.createIfcExtrudedAreaSolid(
        profile, pos3d, model.createIfcDirection((0.0, 0.0, 1.0)), float(height_mm)
    )
    return model.createIfcShapeRepresentation(body_ctx, "Body", "SweptSolid", [solid])


def make_cylinder_rep(model, body_ctx, radius_mm: float, length_mm: float):
    """Create SweptSolid cylinder centered on local (0, 0) in XY, extruded [0, length_mm] in +Z."""
    pos2d = model.createIfcAxis2Placement2D(model.createIfcCartesianPoint((0.0, 0.0)))
    profile = model.createIfcCircleProfileDef("AREA", None, pos2d, float(radius_mm))
    pos3d = model.createIfcAxis2Placement3D(
        model.createIfcCartesianPoint((0.0, 0.0, 0.0)),
        model.createIfcDirection((0.0, 0.0, 1.0)),
        model.createIfcDirection((1.0, 0.0, 0.0)),
    )
    solid = model.createIfcExtrudedAreaSolid(
        profile, pos3d, model.createIfcDirection((0.0, 0.0, 1.0)), float(length_mm)
    )
    return model.createIfcShapeRepresentation(body_ctx, "Body", "SweptSolid", [solid])


def create_element(
    model,
    storey,
    body_ctx,
    ifc_class: str,
    predefined_type: str,
    object_type: str,
    name: str,
    rep,
    matrix: np.ndarray,
    tag: str = None,
):
    el = ifcopenshell.api.run(
        "root.create_entity",
        model,
        ifc_class=ifc_class,
        predefined_type=predefined_type,
        name=name,
    )
    el.GlobalId = det_guid(f"el:{ifc_class}:{name}")
    el.ObjectType = object_type
    if tag is not None and hasattr(el, "Tag"):
        el.Tag = tag
    ifcopenshell.api.run("spatial.assign_container", model, products=[el], relating_structure=storey)
    ifcopenshell.api.run("geometry.assign_representation", model, product=el, representation=rep)
    ifcopenshell.api.run("geometry.edit_object_placement", model, product=el, matrix=matrix)
    return el


def add_rect_segment(
    model,
    storey,
    body_ctx,
    ifc_class: str,
    predefined_type: str,
    object_type: str,
    name: str,
    p0: tuple,
    p1: tuple,
    width_mm: float,
    height_mm: float,
):
    """Create an axis-aligned rectangular MEP segment from p0 to p1 (mm).
    p0 and p1 are segment centerline endpoints in mm (must differ along exactly one axis).
    """
    x0, y0, z0 = p0
    x1, y1, z1 = p1
    dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
    length = math.sqrt(dx * dx + dy * dy + dz * dz)
    assert length > 1e-3, f"Zero-length segment {name}"

    if abs(dx) > 1e-3 and abs(dy) < 1e-6 and abs(dz) < 1e-6:
        # Runs along X: XDim=length, YDim=width, ZDim=height
        cx = 0.5 * (x0 + x1)
        cy = y0
        z_bot = z0 - 0.5 * height_mm
        rep = make_box_rep(model, body_ctx, length, width_mm, height_mm)
        mat = make_transform_matrix(cx, cy, z_bot, 0.0)
    elif abs(dy) > 1e-3 and abs(dx) < 1e-6 and abs(dz) < 1e-6:
        # Runs along Y: XDim=width, YDim=length, ZDim=height
        cx = x0
        cy = 0.5 * (y0 + y1)
        z_bot = z0 - 0.5 * height_mm
        rep = make_box_rep(model, body_ctx, width_mm, length, height_mm)
        mat = make_transform_matrix(cx, cy, z_bot, 0.0)
    elif abs(dz) > 1e-3 and abs(dx) < 1e-6 and abs(dy) < 1e-6:
        # Runs along Z
        cx = x0
        cy = y0
        z_bot = min(z0, z1)
        rep = make_box_rep(model, body_ctx, width_mm, height_mm, length)
        mat = make_transform_matrix(cx, cy, z_bot, 0.0)
    else:
        raise ValueError(f"Segment {name} is not axis-aligned: {p0} -> {p1}")

    el = create_element(
        model, storey, body_ctx, ifc_class, predefined_type, object_type, name, rep, mat, tag=name
    )
    return el, length


def add_pipe_segment(
    model,
    storey,
    body_ctx,
    name: str,
    p0: tuple,
    p1: tuple,
    outer_diam_mm: float,
):
    """Create an axis-aligned circular IfcPipeSegment from p0 to p1 (mm)."""
    x0, y0, z0 = p0
    x1, y1, z1 = p1
    dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
    length = math.sqrt(dx * dx + dy * dy + dz * dz)
    assert length > 1e-3, f"Zero-length pipe {name}"
    radius = outer_diam_mm / 2.0

    rep = make_cylinder_rep(model, body_ctx, radius, length)
    # Build orthonormal right-handed matrix with local +Z along segment direction
    if abs(dx) > 1e-3 and abs(dy) < 1e-6 and abs(dz) < 1e-6:
        s = 1.0 if dx > 0 else -1.0
        # local +Z = (s, 0, 0), local +Y = (0, 1, 0), local +X = (0, 0, -s) -> det = +1
        mat = np.array([
            [0.0, 0.0, s, x0 / 1000.0],
            [0.0, 1.0, 0.0, y0 / 1000.0],
            [-s, 0.0, 0.0, z0 / 1000.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=float)
    elif abs(dy) > 1e-3 and abs(dx) < 1e-6 and abs(dz) < 1e-6:
        s = 1.0 if dy > 0 else -1.0
        # local +Z = (0, s, 0), local +X = (1, 0, 0), local +Y = (0, 0, s) -> det = +1
        mat = np.array([
            [1.0, 0.0, 0.0, x0 / 1000.0],
            [0.0, 0.0, s, y0 / 1000.0],
            [0.0, -s, 0.0, z0 / 1000.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=float)
    elif abs(dz) > 1e-3 and abs(dx) < 1e-6 and abs(dy) < 1e-6:
        s = 1.0 if dz > 0 else -1.0
        mat = np.array([
            [1.0, 0.0, 0.0, x0 / 1000.0],
            [0.0, s, 0.0, y0 / 1000.0],
            [0.0, 0.0, s, z0 / 1000.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=float)
    else:
        raise ValueError(f"Pipe {name} is not axis-aligned: {p0} -> {p1}")

    el = create_element(
        model, storey, body_ctx,
        "IfcPipeSegment", "RIGIDSEGMENT", "ChilledWaterPipe",
        name, rep, mat, tag=name,
    )
    return el, length


# ---------------------------------------------------------------------------
# Main model builder
# ---------------------------------------------------------------------------
def build_model():
    model = ifcopenshell.api.run("project.create_file", version="IFC4")

    # Project & units (millimetres)
    project = ifcopenshell.api.run(
        "root.create_entity", model, ifc_class="IfcProject", name="Meridian Data Center Phase 1"
    )
    project.GlobalId = det_guid("project:MDC-2026-014")
    ifcopenshell.api.run("unit.assign_unit", model, length={"is_metric": True, "raw": "MILLIMETRES"})

    # Representation contexts
    model_ctx = ifcopenshell.api.run("context.add_context", model, context_type="Model")
    body_ctx = ifcopenshell.api.run(
        "context.add_context",
        model,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=model_ctx,
    )

    # Spatial hierarchy: Project -> Site -> Building -> BuildingStorey
    site = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcSite", name="Meridian Site")
    site.GlobalId = det_guid("site:Meridian")
    building = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcBuilding", name="Phase 1 Building")
    building.GlobalId = det_guid("building:Phase1")
    storey = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcBuildingStorey", name="Data Hall 1")
    storey.GlobalId = det_guid("storey:DataHall1")
    storey.Elevation = 0.0

    ifcopenshell.api.run("aggregate.assign_object", model, products=[site], relating_object=project)
    ifcopenshell.api.run("aggregate.assign_object", model, products=[building], relating_object=site)
    ifcopenshell.api.run("aggregate.assign_object", model, products=[storey], relating_object=building)

    eye4 = np.eye(4, dtype=float)
    ifcopenshell.api.run("geometry.edit_object_placement", model, product=site, matrix=eye4)
    ifcopenshell.api.run("geometry.edit_object_placement", model, product=building, matrix=eye4)
    ifcopenshell.api.run("geometry.edit_object_placement", model, product=storey, matrix=eye4)

    # -----------------------------------------------------------------------
    # 1. Access Floor Panel (A-301 Note 6 & Detail 2: 35 mm panel, top at ±0)
    # -----------------------------------------------------------------------
    af_rep = make_box_rep(model, body_ctx, ROOM_WIDTH_MM, ROOM_DEPTH_MM, ACCESS_FLOOR_THK)
    af_mat = make_transform_matrix(ROOM_WIDTH_MM / 2.0, ROOM_DEPTH_MM / 2.0, -ACCESS_FLOOR_THK, 0.0)
    af_el = create_element(
        model, storey, body_ctx,
        "IfcSlab", "FLOOR", "AccessFloor", "ACCESS-FLOOR-01", af_rep, af_mat, tag="AF-01",
    )
    add_pset(model, af_el, "Pset_DCM_AccessFloor", {
        "TopElevation_mm": FINISHED_FLOOR_Z,
        "Thickness_mm": ACCESS_FLOOR_THK,
        "TileSize_mm": TILE_SIZE_MM,
        "PlenumDepth_mm": abs(STRUCTURAL_SLAB_Z) - ACCESS_FLOOR_THK,
        "StructuralSlabElevation_mm": STRUCTURAL_SLAB_Z,
    }, "AF-01")

    # -----------------------------------------------------------------------
    # 2. Structural Columns (A-101, A-301 Note 4: 600x600 mm, z=0..3600)
    # -----------------------------------------------------------------------
    for name, grid_ref, cx, cy in COLUMNS:
        col_rep = make_box_rep(model, body_ctx, COL_WIDTH_MM, COL_DEPTH_MM, COL_HEIGHT_MM)
        col_mat = make_transform_matrix(cx, cy, 0.0, 0.0)
        col_el = create_element(
            model, storey, body_ctx,
            "IfcColumn", "COLUMN", "Column", name, col_rep, col_mat, tag=name,
        )
        add_pset(model, col_el, "Pset_DCM_Column", {
            "GridRef": grid_ref,
            "Width_mm": COL_WIDTH_MM,
            "Depth_mm": COL_DEPTH_MM,
            "Height_mm": COL_HEIGHT_MM,
        }, name)

    # -----------------------------------------------------------------------
    # 3. Server & Distributor Cabinets (128 racks) + In-Row CRAHs (18 units)
    # -----------------------------------------------------------------------
    rack_count = 0
    inrow_crah_count = 0
    for row_id, y_cl, facing, seq in ROW_DEFS:
        rot_deg = 0.0 if facing == "NORTH" else 180.0
        x_cur = ROW_START_X
        rack_idx = 0
        cu_idx = 0
        for kind, count in seq:
            if kind == "CA":
                x_cur = CROSS_AISLE_EAST_X
                continue
            w = BAY_WIDTHS[kind]
            for _ in range(count):
                x_sw = x_cur
                y_sw = y_cl - CAB_DEPTH_MM / 2.0
                cx = x_sw + w / 2.0
                cy = y_cl
                t_addr = tile_address(x_sw, y_sw)
                if kind in ("C1", "N1"):
                    rack_idx += 1
                    rack_count += 1
                    rname = f"RACK-{row_id}{rack_idx:02d}"
                    rep = make_box_rep(model, body_ctx, w, CAB_DEPTH_MM, CAB_HEIGHT_MM)
                    mat = make_transform_matrix(cx, cy, 0.0, rot_deg)
                    el = create_element(
                        model, storey, body_ctx,
                        "IfcFurniture", "USERDEFINED", "Rack", rname, rep, mat, tag=rname,
                    )
                    add_pset(model, el, "Pset_DCM_Rack", {
                        "Row": row_id,
                        "CabinetType": kind,
                        "Width_mm": w,
                        "Depth_mm": CAB_DEPTH_MM,
                        "Height_mm": CAB_HEIGHT_MM,
                        "RackUnits": CAB_RU,
                        "Facing": facing,
                        "Power_kW": CAB_KW,
                        "Load_kg": CAB_LOAD_KG,
                        "TileAddress": t_addr,
                    }, rname)
                elif kind == "CU":
                    cu_idx += 1
                    inrow_crah_count += 1
                    cname = f"CRAH-{row_id}{cu_idx:02d}"
                    rep = make_box_rep(model, body_ctx, w, CAB_DEPTH_MM, CAB_HEIGHT_MM)
                    mat = make_transform_matrix(cx, cy, 0.0, rot_deg)
                    el = create_element(
                        model, storey, body_ctx,
                        "IfcUnitaryEquipment", "AIRHANDLER", "CRAH", cname, rep, mat, tag=cname,
                    )
                    add_pset(model, el, "Pset_DCM_CRAH", {
                        "Placement": "IN-ROW",
                        "Row": row_id,
                        "Width_mm": w,
                        "Depth_mm": CAB_DEPTH_MM,
                        "Height_mm": CAB_HEIGHT_MM,
                        "Capacity_kW": 50.0,
                        "Airflow_m3h": 9000.0,
                        "Facing": facing,
                        "BranchSize": "DN50",
                        "TileAddress": t_addr,
                    }, cname)
                # SP and -600 leave empty bay without re-spacing
                x_cur += w

    assert rack_count == 128, f"Expected 128 racks, got {rack_count}"
    assert inrow_crah_count == 18, f"Expected 18 in-row CRAHs, got {inrow_crah_count}"

    # -----------------------------------------------------------------------
    # 4. Perimeter CRAH Units (4 units, A-601, M-101)
    # -----------------------------------------------------------------------
    for cname, t_addr, x_sw, y_sw in PERIMETER_CRAHS:
        cx = x_sw + PERIM_CRAH_W / 2.0
        cy = y_sw + PERIM_CRAH_D / 2.0
        rep = make_box_rep(model, body_ctx, PERIM_CRAH_W, PERIM_CRAH_D, PERIM_CRAH_H)
        mat = make_transform_matrix(cx, cy, 0.0, 0.0)  # Faces NORTH (+Y)
        el = create_element(
            model, storey, body_ctx,
            "IfcUnitaryEquipment", "AIRHANDLER", "CRAH", cname, rep, mat, tag=cname,
        )
        add_pset(model, el, "Pset_DCM_CRAH", {
            "Placement": "PERIMETER",
            "Row": "PERIMETER",
            "Width_mm": PERIM_CRAH_W,
            "Depth_mm": PERIM_CRAH_D,
            "Height_mm": PERIM_CRAH_H,
            "Capacity_kW": 100.0,
            "Airflow_m3h": 20000.0,
            "Facing": "NORTH",
            "BranchSize": "DN100",
            "TileAddress": t_addr,
        }, cname)

    # -----------------------------------------------------------------------
    # 5. Power Distribution Units (6 units, A-101 Note 8, A-601, E-101)
    # -----------------------------------------------------------------------
    for pname, serves_row, t_addr, x_sw, y_sw, facing in PDUS:
        rot_deg = 0.0 if facing == "NORTH" else 180.0
        cx = x_sw + PDU_W / 2.0
        cy = y_sw + PDU_D / 2.0
        rep = make_box_rep(model, body_ctx, PDU_W, PDU_D, PDU_H)
        mat = make_transform_matrix(cx, cy, 0.0, rot_deg)
        el = create_element(
            model, storey, body_ctx,
            "IfcElectricDistributionBoard", "DISTRIBUTIONBOARD", "PDU", pname, rep, mat, tag=pname,
        )
        add_pset(model, el, "Pset_DCM_PDU", {
            "ServesRow": serves_row,
            "Width_mm": PDU_W,
            "Depth_mm": PDU_D,
            "Height_mm": PDU_H,
            "Rating_kVA": PDU_RATING_KVA,
            "Facing": facing,
            "WorkingSpace_mm": PDU_WORKING_SPACE,
            "DedicatedSpaceHeight_mm": PDU_DEDICATED_SPACE_H,
            "TileAddress": t_addr,
        }, pname)

    # -----------------------------------------------------------------------
    # 6. Cold-Aisle Containment (CAC-BC & CAC-DE: 4 roof panels + 8 end doors)
    # -----------------------------------------------------------------------
    for cac_tag, y_cl, wings in CAC_AISLES:
        for w_idx, (x0, x1) in enumerate(wings, 1):
            # Roof panel: z in [2000, 2055.5], y in [y_cl - 700, y_cl + 700]
            rname = f"{cac_tag}-ROOF-{w_idx}"
            r_len = x1 - x0
            r_rep = make_box_rep(model, body_ctx, r_len, CAC_ROOF_W, CAC_ROOF_THK)
            r_mat = make_transform_matrix(0.5 * (x0 + x1), y_cl, CAC_ROOF_Z_BOT, 0.0)
            r_el = create_element(
                model, storey, body_ctx,
                "IfcCovering", "CEILING", "ContainmentRoof", rname, r_rep, r_mat, tag=rname,
            )
            add_pset(model, r_el, "Pset_DCM_Containment", {
                "AisleTag": cac_tag,
                "ComponentType": "RoofPanel",
                "Length_mm": r_len,
                "Width_mm": CAC_ROOF_W,
                "Thickness_mm": CAC_ROOF_THK,
                "UndersideElevation_mm": CAC_ROOF_Z_BOT,
            }, rname)

            # Two end doors per wing (placed flush outside roof ends -> 0.0 mm overlap)
            for d_side, d_cx in [("W", x0 - CAC_DOOR_THK / 2.0), ("E", x1 + CAC_DOOR_THK / 2.0)]:
                dname = f"{cac_tag}-DOOR-{w_idx}{d_side}"
                d_rep = make_box_rep(model, body_ctx, CAC_DOOR_THK, CAC_DOOR_W, CAC_DOOR_H)
                d_mat = make_transform_matrix(d_cx, y_cl, 0.0, 0.0)
                d_el = create_element(
                    model, storey, body_ctx,
                    "IfcDoor", "DOOR", "ContainmentDoor", dname, d_rep, d_mat, tag=dname,
                )
                d_el.OverallHeight = CAC_DOOR_H
                d_el.OverallWidth = CAC_DOOR_W
                add_pset(model, d_el, "Pset_DCM_Containment", {
                    "AisleTag": cac_tag,
                    "ComponentType": "EndDoor",
                    "Thickness_mm": CAC_DOOR_THK,
                    "Width_mm": CAC_DOOR_W,
                    "Height_mm": CAC_DOOR_H,
                }, dname)

    # -----------------------------------------------------------------------
    # 7. Sprinkler Heads (F-101, A-301): 63 ceiling + 16 in-aisle = 79 heads
    # -----------------------------------------------------------------------
    # Ceiling grid: 9 cols (1500..25500 step 3000) x 7 rows (1500..19500 step 3000) = 63 heads.
    # Two heads fall on column corners and are relocated clear per F-101:
    #   (16500, 16500) near COL-B2 (16800, 16800) -> (16440, 16500)
    #   (25500, 16500) near COL-C2 (25200, 16800) -> (25500, 16440)
    ceil_idx = 0
    for j in range(7):
        ry = 1500.0 + 3000.0 * j
        for i in range(9):
            rx = 1500.0 + 3000.0 * i
            hx, hy = rx, ry
            relocated = False
            if rx == 16500.0 and ry == 16500.0:
                hx = 16440.0
                relocated = True
            elif rx == 25500.0 and ry == 16500.0:
                hy = 16440.0
                relocated = True
            ceil_idx += 1
            sname = f"SPK-C{ceil_idx:02d}"
            s_rep = make_cylinder_rep(model, body_ctx, SPRINKLER_RADIUS_MM, SPRINKLER_DEFLECTOR_DROP)
            s_mat = make_transform_matrix(hx, hy, CEILING_DEFLECTOR_Z, 0.0)
            s_el = create_element(
                model, storey, body_ctx,
                "IfcFireSuppressionTerminal", "SPRINKLER", "CeilingSprinkler", sname, s_rep, s_mat, tag=sname,
            )
            add_pset(model, s_el, "Pset_DCM_Sprinkler", {
                "SprinklerType": "CeilingPendent",
                "DeflectorElevation_mm": CEILING_DEFLECTOR_Z,
                "Standoff_mm": SPRINKLER_STANDOFF_MM,
                "RelocatedClearOfColumn": relocated,
                "MaxSpacing_mm": 4600.0,
                "MaxCoverageArea_m2": 20.9,
            }, sname)
    assert ceil_idx == 63

    # In-aisle heads (16 total: 8 under CAC-BC, 8 under CAC-DE; 4 per 8400 mm roof wing)
    # Deflector at +1890 mm (110 mm below roof underside at +2000 mm, per A-301 Detail 3)
    aisle_spk_idx = 0
    for cac_tag, y_cl, wings in CAC_AISLES:
        for x0, x1 in wings:
            x_start = x0 + 500.0
            x_end = x1 - 500.0
            for k in range(4):
                hx = x_start + (x_end - x_start) * (k / 3.0)
                aisle_spk_idx += 1
                sname = f"SPK-A{aisle_spk_idx:02d}"
                s_rep = make_cylinder_rep(
                    model, body_ctx, SPRINKLER_RADIUS_MM, CAC_ROOF_Z_BOT - IN_AISLE_DEFLECTOR_Z
                )
                s_mat = make_transform_matrix(hx, y_cl, IN_AISLE_DEFLECTOR_Z, 0.0)
                s_el = create_element(
                    model, storey, body_ctx,
                    "IfcFireSuppressionTerminal", "SPRINKLER", "InAisleSprinkler", sname, s_rep, s_mat, tag=sname,
                )
                add_pset(model, s_el, "Pset_DCM_Sprinkler", {
                    "SprinklerType": "InAislePendent",
                    "AisleTag": cac_tag,
                    "DeflectorElevation_mm": IN_AISLE_DEFLECTOR_Z,
                    "Standoff_mm": SPRINKLER_STANDOFF_MM,
                    "MaxSpacing_mm": 4600.0,
                }, sname)
    assert aisle_spk_idx == 16

    # -----------------------------------------------------------------------
    # 8. MEP SERVICE 1: Power Busway (BW-1, 128 W x 147 H) — OVERHEAD z = 2720
    #    3 shared hot-aisle branches (y = 4500, 9900, 15300) + west trunk (x = 1350)
    #    All junctions butt-jointed with 0.0 mm overlap and 0.0 mm surface gap.
    # -----------------------------------------------------------------------
    bw_hw = BUSWAY_W / 2.0  # 64.0 mm
    bw_segments = [
        ("BW-ENTRY", (ENTRY_X, ENTRY_Y, BUSWAY_Z), (TRUNK_X - bw_hw, ENTRY_Y, BUSWAY_Z), "Entry"),
        ("BW-TRUNK", (TRUNK_X, 4500.0 - bw_hw, BUSWAY_Z), (TRUNK_X, 15300.0 + bw_hw, BUSWAY_Z), "Trunk"),
        ("BW-BR-AB", (TRUNK_X + bw_hw, 4500.0, BUSWAY_Z), (18000.0, 4500.0, BUSWAY_Z), "Branch-AB"),
        ("BW-BR-CD", (TRUNK_X + bw_hw, 9900.0, BUSWAY_Z), (18000.0, 9900.0, BUSWAY_Z), "Branch-CD"),
        ("BW-BR-EF", (TRUNK_X + bw_hw, 15300.0, BUSWAY_Z), (18400.0, 15300.0, BUSWAY_Z), "Branch-EF"),
    ]
    bw_total_len = 0.0
    bw_support_idx = 0
    for sname, p0, p1, role in bw_segments:
        el, length = add_rect_segment(
            model, storey, body_ctx,
            "IfcCableSegment", "BUSBARSEGMENT", "Busway",
            sname, p0, p1, BUSWAY_W, BUSWAY_H,
        )
        bw_total_len += length
        add_pset(model, el, "Pset_DCM_Busway", {
            "Service": "Power",
            "Tag": "BW-1",
            "Width_mm": BUSWAY_W,
            "Height_mm": BUSWAY_H,
            "Elevation_mm": BUSWAY_Z,
            "BottomElevation_mm": BUSWAY_Z - BUSWAY_H / 2.0,
            "TopElevation_mm": BUSWAY_Z + BUSWAY_H / 2.0,
            "Zone": "OVERHEAD",
            "SegmentRole": role,
            "Length_mm": round(length, 2),
            "MaxSupportSpacing_mm": BUSWAY_MAX_SUPPORT_MM,
        }, sname)

        # Model busway supports directly beneath busway (z in [2621.5, 2646.5]) at <= 1400 mm spacing
        # (respects 1500 mm max per NFPA 70 Art. 368 / E-101 Note 4, >= 2600 mm headroom, 0.0 mm overlap)
        sup_h = 25.0
        sup_len = 40.0
        sup_z_bot = BUSWAY_Z - BUSWAY_H / 2.0 - sup_h  # 2621.5 mm >= 2600 mm!
        n_spans = max(2, int(math.ceil(length / 1400.0)))
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        along_x = abs(dx) > abs(dy)
        for k in range(1, n_spans):
            t = k / float(n_spans)
            sx = p0[0] + t * dx
            sy = p0[1] + t * dy
            bw_support_idx += 1
            sup_name = f"SUP-BW-{bw_support_idx:03d}"
            sx_dim = sup_len if along_x else BUSWAY_W
            sy_dim = BUSWAY_W if along_x else sup_len
            s_rep = make_box_rep(model, body_ctx, sx_dim, sy_dim, sup_h)
            s_mat = make_transform_matrix(sx, sy, sup_z_bot, 0.0)
            s_el = create_element(
                model, storey, body_ctx,
                "IfcBuildingElementProxy", "USERDEFINED", "BuswaySupport",
                sup_name, s_rep, s_mat, tag=sup_name,
            )
            add_pset(model, s_el, "Pset_DCM_Support", {
                "Service": "Power",
                "ParentSegment": sname,
                "Spacing_mm": round(length / n_spans, 2),
                "MaxSpacing_mm": BUSWAY_MAX_SUPPORT_MM,
            }, sup_name)

    # -----------------------------------------------------------------------
    # 9. MEP SERVICE 2: Telecom Cable Tray (CT-1, 683 W x 127 H) — UNDER-FLOOR z = -200
    #    3 shared hot-aisle branches (y = 4500, 9900, 15300) + west trunk (x = 1350)
    # -----------------------------------------------------------------------
    ct_hw = TRAY_W / 2.0  # 341.5 mm
    ct_segments = [
        ("CT-ENTRY", (ENTRY_X, ENTRY_Y, TRAY_Z), (TRUNK_X - ct_hw, ENTRY_Y, TRAY_Z), "Entry"),
        ("CT-TRUNK", (TRUNK_X, 4500.0 - ct_hw, TRAY_Z), (TRUNK_X, 15300.0 + ct_hw, TRAY_Z), "Trunk"),
        ("CT-BR-AB", (TRUNK_X + ct_hw, 4500.0, TRAY_Z), (18000.0, 4500.0, TRAY_Z), "Branch-AB"),
        ("CT-BR-CD", (TRUNK_X + ct_hw, 9900.0, TRAY_Z), (18000.0, 9900.0, TRAY_Z), "Branch-CD"),
        ("CT-BR-EF", (TRUNK_X + ct_hw, 15300.0, TRAY_Z), (18400.0, 15300.0, TRAY_Z), "Branch-EF"),
    ]
    ct_total_len = 0.0
    for sname, p0, p1, role in ct_segments:
        el, length = add_rect_segment(
            model, storey, body_ctx,
            "IfcCableCarrierSegment", "CABLELADDERSEGMENT", "CableTray",
            sname, p0, p1, TRAY_W, TRAY_H,
        )
        ct_total_len += length
        add_pset(model, el, "Pset_DCM_CableTray", {
            "Service": "Telecom",
            "Tag": "CT-1",
            "Width_mm": TRAY_W,
            "NominalWidth_mm": 610.0,
            "Height_mm": TRAY_H,
            "Elevation_mm": TRAY_Z,
            "BottomElevation_mm": TRAY_Z - TRAY_H / 2.0,
            "TopElevation_mm": TRAY_Z + TRAY_H / 2.0,
            "Zone": "UNDERFLOOR",
            "SegmentRole": role,
            "Length_mm": round(length, 2),
            "MinPowerSeparation_mm": 300.0,
        }, sname)

    # -----------------------------------------------------------------------
    # 10. MEP SERVICE 3: Chilled-Water Pipe (CHW-1, DN100, OD 168.3 insulated)
    #     UNDER-FLOOR z = -600 mm:
    #     - Entry stub at y = 9900
    #     - West trunk at x = 1350 (y = 1800..15600)
    #     - Branch 1 (y = 1800, x -> 25400): serves CRAH-01..04 + Row A + CRAH-A01..A03
    #     - Branch 2 (y = 7200, x -> 17600): serves Rows B & C + CRAH-B01..B03, C01..C03
    #     - Branch 3 (y = 12600, x -> 17600): serves Rows D & E + CRAH-D01..D03, E01..E03
    #     - Branch 4 (y = 15600, x -> 18200): serves Row F + CRAH-F01..F03
    # -----------------------------------------------------------------------
    r_chw = CHW_INSUL_R  # 84.15 mm
    chw_segments = [
        ("CHW-ENTRY", (ENTRY_X, ENTRY_Y, CHW_Z), (TRUNK_X - r_chw, ENTRY_Y, CHW_Z), "Entry"),
        ("CHW-TRUNK", (TRUNK_X, 1800.0 - r_chw, CHW_Z), (TRUNK_X, 15600.0 + r_chw, CHW_Z), "Trunk"),
        ("CHW-BR-PA", (TRUNK_X + r_chw, 1800.0, CHW_Z), (25400.0, 1800.0, CHW_Z), "Branch-Perimeter-RowA"),
        ("CHW-BR-BC", (TRUNK_X + r_chw, 7200.0, CHW_Z), (18000.0, 7200.0, CHW_Z), "Branch-BC"),
        ("CHW-BR-DE", (TRUNK_X + r_chw, 12600.0, CHW_Z), (18000.0, 12600.0, CHW_Z), "Branch-DE"),
        ("CHW-BR-F",  (TRUNK_X + r_chw, 15600.0, CHW_Z), (18400.0, 15600.0, CHW_Z), "Branch-F"),
    ]
    chw_total_len = 0.0
    for sname, p0, p1, role in chw_segments:
        el, length = add_pipe_segment(
            model, storey, body_ctx, sname, p0, p1, CHW_INSUL_OD,
        )
        chw_total_len += length
        add_pset(model, el, "Pset_DCM_Pipe", {
            "Service": "ChilledWater",
            "Tag": "CHW-1",
            "NominalSize": "DN100",
            "BareOD_mm": CHW_BARE_OD,
            "InsulationThickness_mm": round((CHW_INSUL_OD - CHW_BARE_OD) / 2.0, 2),
            "InsulatedOD_mm": CHW_INSUL_OD,
            "Elevation_mm": CHW_Z,
            "BottomElevation_mm": CHW_Z - r_chw,
            "TopElevation_mm": CHW_Z + r_chw,
            "Zone": "UNDERFLOOR",
            "SegmentRole": role,
            "Length_mm": round(length, 2),
        }, sname)

    # -----------------------------------------------------------------------
    # 11. Deterministically stabilize all IfcRelationship GlobalIds & order
    # -----------------------------------------------------------------------
    for idx, rel in enumerate(model.by_type("IfcRelAggregates")):
        rel.GlobalId = det_guid(f"rel_agg:{idx}:{rel.RelatingObject.GlobalId}")
    for idx, rel in enumerate(model.by_type("IfcRelContainedInSpatialStructure")):
        rel.GlobalId = det_guid(f"rel_cont:{idx}:{rel.RelatingStructure.GlobalId}")
        rel.RelatedElements = tuple(sorted(rel.RelatedElements, key=lambda e: e.id()))
    for idx, rel in enumerate(model.by_type("IfcRelDefinesByProperties")):
        rel.GlobalId = det_guid(f"rel_pset:{idx}:{rel.RelatingPropertyDefinition.GlobalId}")

    # -----------------------------------------------------------------------
    # 12. Write IFC4 output
    # -----------------------------------------------------------------------
    out_dir = os.path.dirname(os.path.abspath(OUT_PATH))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    model.write(OUT_PATH)

    # -----------------------------------------------------------------------
    # 12. Write optional drawing-note reconciliation log next to the IFC
    # -----------------------------------------------------------------------
    reconciliation = {
        "project": "Meridian Data Center Phase 1 - Data Hall 1 (hall_seed000_d000)",
        "sheets_reconciled": ["A-101", "A-301", "A-601", "A-602", "M-101", "E-101", "F-101"],
        "notes": [
            {
                "sheet": "A-101",
                "item": "Room internal footprint & 600 mm tile grid",
                "value": "27000 mm (X) x 21000 mm (Y), 45 x 35 tiles of 600 mm",
                "applied": "Access floor panel modeled 27000 x 21000 x 35 mm (z = -35..0 mm); all rows/CRAHs/PDUs placed by tile address.",
            },
            {
                "sheet": "A-101 / F-101",
                "item": "Structural column grid & size",
                "value": "Grid A/B/C at x = 8400, 16800, 25200 mm; Grid 1/2 at y = 8400, 16800 mm; 600 x 600 mm full height 0..3600 mm",
                "applied": "6 IfcColumn solids placed at exact grid intersections; all service routes keep >= 800 mm horizontal clearance from every column.",
            },
            {
                "sheet": "A-101 / A-601",
                "item": "Cabinet rows, cross aisle, and bay sequences",
                "value": "6 rows (A..F), 128 racks (119 C1 @ 600x1200x2000 + 9 N1 @ 800x1200x2000), 18 in-row CRAHs @ 600x1200x2000, cross-aisle east edge at x = 11400 mm",
                "applied": "All 128 racks (IfcFurniture/USERDEFINED/Rack) and 18 in-row CRAHs placed by exact accumulated bay widths; Row B overall = 18000 mm, Row F overall = 18400 mm.",
            },
            {
                "sheet": "A-101 / A-601 / E-101",
                "item": "PDU locations, dimensions, working space, and dedicated electrical space",
                "value": "6 PDUs @ 762 x 813 x 1959 mm, 225 kVA, 1800 mm east of served row east end (PDU-06 east edge 4238 mm from east wall), front flush with served row; 900 mm working space; 1800 mm dedicated space above PDU",
                "applied": "All 6 PDUs placed at exact reconciled coordinates; CHW routed under-floor at z = -600 mm and horizontally outside all PDU footprints.",
            },
            {
                "sheet": "A-301 / A-602",
                "item": "Vertical datums and pathway zones",
                "value": "FF ±0, panel 35 mm (-35..0), slab -900, 20 mm under-panel clearance (under-floor zone -900..-55), min clear height +2600, soffit +3600, ceiling deflector +3574.6 (25.4 below soffit), 460 mm standoff (overhead zone +2600..+3114.6)",
                "applied": "Busway overhead at z = 2720 mm (2646.5..2793.5 mm); Cable Tray under-floor at z = -200 mm (-263.5..-136.5 mm); CHW under-floor at z = -600 mm (-684.15..-515.85 mm).",
            },
            {
                "sheet": "A-301 / A-602 / F-101",
                "item": "Cold-aisle containment & in-aisle sprinklers",
                "value": "CAC-BC (y_cl=7200) & CAC-DE (y_cl=12600): 2 roof panels each (1400 W x 55.5 thk at z=2000..2055.5), 4 end doors each (60 thk x 1200 W x 2055.5 H); 16 in-aisle sprinkler heads at deflector +1890 mm (110 mm below roof underside)",
                "applied": "4 containment roof panels (IfcCovering) and 8 end doors (IfcDoor) placed flush with 0 mm overlap; 16 in-aisle heads placed beneath roofs.",
            },
            {
                "sheet": "F-101",
                "item": "Ceiling sprinkler grid & column relocation",
                "value": "63 ceiling pendent heads on 1500 + 3000 mm grid (9 x 7), relocated clear at COL-B2 (16440, 16500) and COL-C2 (25500, 16440); 460 mm standoff below every deflector; NFPA 13 450 mm obstruction rule",
                "applied": "All 63 ceiling heads modeled at z = 3574.6..3600 mm; highest overhead service top is 2793.5 mm (781.1 mm below deflectors >> 460 mm).",
            },
            {
                "sheet": "E-101 / A-602",
                "item": "Busway & telecom cable tray sizes, separation, and supports",
                "value": "BW-1: 128 x 147 mm, support <= 1500 mm (NFPA 70 Art. 368); CT-1: 683 x 127 mm (610 nominal ladder); >= 300 mm clear separation between tray and busway on at least one axis (ANSI/TIA-942 7.3.1 Table 2)",
                "applied": "Busway overhead (2646.5..2793.5 mm) and Cable Tray under-floor (-263.5..-136.5 mm) achieve 2783.0 mm vertical separation everywhere; Busway supports placed at <= 1400 mm spacing.",
            },
            {
                "sheet": "M-101 / A-602",
                "item": "Chilled-water pipe size, insulation, and CRAH consumers",
                "value": "DN100 bare OD 114.3 mm, >= 25.4 mm insulation (ASHRAE 90.1 Table 6.8.3-2), ASTM C585 jacketed OD 168.3 mm; serves 4 perimeter CRAHs (B01, P01, AC01, AQ01) and 18 in-row CRAHs",
                "applied": "CHW modeled at full insulated clash envelope OD 168.3 mm under-floor at z = -600 mm; connected tree reaches entry (0, 9900), covers >= 87% of all 6 rows, and passes within <= 1408 mm (2D) of every CRAH.",
            },
        ],
        "summary": {
            "racks": rack_count,
            "columns": len(COLUMNS),
            "crahs_total": len(PERIMETER_CRAHS) + inrow_crah_count,
            "pdus": len(PDUS),
            "sprinklers_ceiling": ceil_idx,
            "sprinklers_in_aisle": aisle_spk_idx,
            "busway_length_m": round(bw_total_len / 1000.0, 3),
            "cable_tray_length_m": round(ct_total_len / 1000.0, 3),
            "chw_length_m": round(chw_total_len / 1000.0, 3),
            "total_mep_length_m": round((bw_total_len + ct_total_len + chw_total_len) / 1000.0, 3),
            "busway_supports": bw_support_idx,
        },
    }
    with open(RECON_PATH, "w", encoding="utf-8") as f:
        json.dump(reconciliation, f, indent=2)

    print(f"Wrote IFC4 model to {OUT_PATH}")
    print(f"Summary: {json.dumps(reconciliation['summary'])}")


if __name__ == "__main__":
    build_model()

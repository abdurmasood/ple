"""Checks that a deliverable opens as its type and holds the parts it must.

Pure functions on bytes, with no I/O and no knowledge of any task: `gate.py`
fetches each declared file from the task container and calls `check`. A check
tests that a grader could read the file, never that its content is right.

Covered types: zip (and the files inside it), docx, xlsx, pptx, OpenDocument,
pdf, json, jsonl, csv, plain text (md, txt and the like), xml, py (parses),
ifc and step, dxf, png, jpeg and FreeCAD files. Any other file only has to
exist and not be empty.
"""

from __future__ import annotations

import ast
import collections
import csv
import dataclasses
import fnmatch
import io
import json
import logging
import posixpath
import re
from typing import Any, Callable
import zipfile
from xml.etree import ElementTree

try:
  import pypdf  # pylint: disable=g-import-not-at-top
except ImportError:  # the light PDF check below still runs
  pypdf = None
else:
  logging.getLogger("pypdf").setLevel(logging.ERROR)

# Text kept per file for matching parts, in characters.
MAX_TEXT = 4_000_000
# PDF pages read for text; the page count covers all of them.
MAX_PDF_PAGES = 400
# Files inside a zip larger than this are listed but not opened.
MAX_MEMBER_BYTES = 64 << 20
# Characters of a reason shown to the agent.
MAX_REASON = 300

# Each kind of file, the extensions and type names that select it, and how it
# is named in messages.
KINDS: dict[str, tuple[tuple[str, ...], str]] = {
    "zip": (("zip",), "a zip archive"),
    "docx": (("docx", "docm", "dotx"), "a Word document"),
    "xlsx": (("xlsx", "xlsm", "xltx"), "an Excel workbook"),
    "pptx": (("pptx", "pptm"), "a PowerPoint deck"),
    "odf": (("odt", "ods", "odp"), "an OpenDocument file"),
    "pdf": (("pdf",), "a PDF"),
    "json": (("json", "geojson"), "JSON"),
    "jsonl": (("jsonl", "ndjson"), "JSON Lines"),
    "csv": (("csv", "tsv"), "CSV"),
    "text": (
        (
            "md",
            "markdown",
            "txt",
            "text",
            "rst",
            "tex",
            "log",
            "yaml",
            "yml",
            "toml",
            "ini",
            "cfg",
            "html",
            "htm",
            "sh",
            "bat",
            "m",
            "r",
            "sql",
        ),
        "text",
    ),
    "xml": (("xml", "svg", "kml", "gml", "xsd"), "XML"),
    "py": (("py",), "Python"),
    "ifc": (("ifc",), "an IFC model"),
    "step": (("step", "stp"), "a STEP file"),
    "dxf": (("dxf",), "a DXF drawing"),
    "png": (("png",), "a PNG image"),
    "jpeg": (("jpg", "jpeg"), "a JPEG image"),
    "fcstd": (("fcstd",), "a FreeCAD file"),
}
_ALIASES = {
    alias: kind for kind, (aliases, _) in KINDS.items() for alias in aliases
}
# Words in a free-form type ("Word memo", "Excel workbook") that name a kind.
_WORDS = {
    "word": "docx",
    "excel": "xlsx",
    "spreadsheet": "xlsx",
    "workbook": "xlsx",
    "powerpoint": "pptx",
    "slides": "pptx",
    "opendocument": "odf",
    "python": "py",
    "script": "py",
    "archive": "zip",
    "freecad": "fcstd",
    "image": "",
}


class Unreadable(Exception):
  """Raised when a file does not open as its kind; the message says why."""


@dataclasses.dataclass
class Parsed:
  """What an opened file holds, for matching its parts."""

  summary: str  # what it is, for the agent and the log
  text: str = ""  # its readable text
  names: list[str] = dataclasses.field(default_factory=list)  # headings, sheets
  members: list[str] | None = None  # the files inside an archive
  problems: list[str] = dataclasses.field(default_factory=list)
  warnings: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Result:
  """The outcome of checking one deliverable."""

  ok: bool
  problems: list[str]  # why it fails, written for the agent
  summary: str  # what the file holds
  warnings: list[str] = dataclasses.field(default_factory=list)


def kind_of(declared: str, path: str) -> tuple[str, str]:
  """Returns the kind to check a file as, and a problem if the two disagree.

  The file's extension decides when it names a kind, as graders go by the
  file's name; otherwise the declared type does. A declared type given as an
  extension (`docx`, `.pdf`) that names a different kind than the file's
  extension is reported as a problem.

  Args:
    declared: The type the agent declared, e.g. `docx` or `Word memo`.
    path: The file's path.

  Returns:
    `(kind, problem)`: a key of `KINDS` (or `file` when neither names one) and
    an empty string or a description of the disagreement.
  """
  by_type, exact = _kind_from_type(declared)
  ext = posixpath.splitext(path)[1].lstrip(".").lower()
  by_ext = _ALIASES.get(ext)
  if by_ext:
    if exact and by_type and by_type != by_ext:
      return by_ext, (
          f"it is declared as {declared.strip()}, but its file name ends in"
          f" .{ext}"
      )
    return by_ext, ""
  return by_type or "file", ""


def _kind_from_type(declared: str) -> tuple[str | None, bool]:
  """Maps a declared type such as `.DOCX` or `Excel workbook` to a kind.

  Returns:
    `(kind, exact)`: the kind or `None`, and whether the type was given as an
    extension rather than in words.
  """
  text = (declared or "").strip().lower()
  if not text:
    return None, False
  key = text.lstrip(".").split("/")[-1]  # "application/pdf" -> "pdf"
  if key in _ALIASES:
    return _ALIASES[key], True
  for word in re.findall(r"[a-z0-9]+", text):
    if word in _ALIASES:
      return _ALIASES[word], False
    if _WORDS.get(word):
      return _WORDS[word], False
  return None, False


def label(kind: str) -> str:
  """Returns how `kind` is named in messages, e.g. `a Word document`."""
  return KINDS[kind][1] if kind in KINDS else "a file"


def check(
    path: str, declared: str, data: bytes, parts: list[str] | None = None
) -> Result:
  """Checks that a file opens as its type and holds every one of `parts`.

  Args:
    path: The file's path; its extension selects the type (see `kind_of`).
    declared: The type the agent declared for it.
    data: The file's bytes.
    parts: Strings the file must hold: headings, sheet or column names, keys,
      or for an archive the names of the files inside it.

  Returns:
    The `Result`; it passes when there are no problems.
  """
  kind, mismatch = kind_of(declared, path)
  parts = [p for p in parts or [] if isinstance(p, str) and p.strip()]
  problems = [mismatch] if mismatch else []
  if not data:
    return Result(False, problems + ["the file is empty"], "empty")
  opener = OPENERS.get(kind)
  if opener is None:
    summary = f"{_size(len(data))}, a type the harness does not open"
    return Result(not problems, problems, summary)
  try:
    parsed = opener(data)
  except Unreadable as exc:
    reason = _short(str(exc))
    problems.append(f"it does not open as {label(kind)}: {reason}")
    return Result(False, problems, "unreadable")
  problems += parsed.problems
  missing = missing_parts(parsed, parts)
  if missing:
    problems.append(
        "it does not hold these listed parts: "
        + "; ".join(repr(p) for p in missing)
    )
  return Result(not problems, problems, parsed.summary, parsed.warnings)


def text_of(path: str, declared: str, data: bytes) -> str:
  """Returns a file's readable text, as `check` reads it.

  Args:
    path: The file's path; its extension selects the type (see `kind_of`).
    declared: The type the agent declared for it.
    data: The file's bytes.

  Returns:
    The text, e.g. a Word document's paragraphs and table cells, one a line.

  Raises:
    Unreadable: If the file does not open as its type, or the harness does
      not read that type.
  """
  kind, _ = kind_of(declared, path)
  opener = OPENERS.get(kind)
  if opener is None:
    raise Unreadable(f"the harness does not read {label(kind)}")
  if not data:
    raise Unreadable("the file is empty")
  return opener(data).text


def missing_parts(parsed: Parsed, parts: list[str]) -> list[str]:
  """Returns the parts that `parsed` does not hold.

  An archive's parts are file names matched against the files inside it
  (exact, by trailing path, by base name, or as a glob such as `*.csv`). Any
  other file's parts are matched, ignoring case, spacing, dashes, quotes and
  markdown marks, against its names (headings, sheets, columns, keys) and its
  text.

  Args:
    parsed: The opened file.
    parts: The parts to look for.

  Returns:
    The parts not found, in their given order.
  """
  if parsed.members is not None:
    return [p for p in parts if not _member_matches(p, parsed.members)]
  names = {_norm(n) for n in parsed.names}
  text = _norm(parsed.text)
  missing = []
  for part in parts:
    want = _norm(part)
    if want and want not in names and want not in text:
      missing.append(part)
  return missing


_DASHES = dict.fromkeys(
    map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-"
)
_QUOTES = {
    ord("\u2018"): "'",
    ord("\u2019"): "'",
    ord("\u201c"): '"',
    ord("\u201d"): '"',
    ord("\u00a0"): " ",
}
_MARKS = re.compile(r"[*_#`]+")


def _norm(text: str) -> str:
  """Lowercases and flattens `text`, so parts match whatever the styling."""
  text = text.translate(_DASHES).translate(_QUOTES)
  return " ".join(_MARKS.sub(" ", text).casefold().split())


def _member_matches(part: str, members: list[str]) -> bool:
  """Checks whether archive member names hold `part` (see `missing_parts`)."""
  want = part.strip().replace("\\", "/").casefold()
  want = want.removeprefix("./").rstrip("/")
  if not want:
    return True
  for member in members:
    name = member.casefold().rstrip("/")
    if (
        name == want
        or name.endswith("/" + want)
        or name.startswith(want + "/")
        or f"/{want}/" in f"/{name}"
        or fnmatch.fnmatchcase(name, want)
        or fnmatch.fnmatchcase(posixpath.basename(name), want)
    ):
      return True
  return False


def _short(text: str) -> str:
  """Cuts a reason to `MAX_REASON` characters on one line."""
  text = " ".join(text.split())
  return text if len(text) <= MAX_REASON else text[: MAX_REASON - 3] + "..."


def _count(n: int, noun: str, plural: str = "") -> str:
  """Formats a count with its noun, e.g. `1 sheet` or `3 sheets`."""
  return f"{n:,} {noun}" if n == 1 else f"{n:,} {plural or noun + 's'}"


def _size(n: int) -> str:
  """Formats a byte count, e.g. `52 KB`."""
  if n < 1000:
    return f"{n} bytes"
  if n < 1_000_000:
    return f"{n / 1000:.0f} KB"
  return f"{n / 1_000_000:.1f} MB"


def _named(node: ElementTree.Element, name: str) -> bool:
  """Checks an element's local name, whatever its namespace.

  Office files come in a transitional and a strict flavour with different
  namespaces, so elements are matched by local name.
  """
  return node.tag == name or node.tag.endswith("}" + name)


def _all(root: ElementTree.Element, name: str) -> list[ElementTree.Element]:
  """Returns every element under `root` with the local name `name`."""
  return [node for node in root.iter() if _named(node, name)]


def _child(node: ElementTree.Element, *path: str) -> ElementTree.Element | None:
  """Follows child elements by local name, e.g. `_child(p, "pPr", "pStyle")`."""
  for name in path:
    node = next((c for c in node if _named(c, name)), None)
    if node is None:
      return None
  return node


def _attr(node: ElementTree.Element | None, name: str) -> str:
  """Returns an attribute by local name, whatever its namespace."""
  if node is None:
    return ""
  for key, value in node.attrib.items():
    if key == name or key.endswith("}" + name):
      return value
  return ""


def _cap(text: str) -> str:
  """Keeps the first `MAX_TEXT` characters of `text`."""
  return text[:MAX_TEXT]


def _decode(data: bytes) -> str:
  """Decodes text: UTF-8 (with or without a BOM), else Windows-1252.

  Raises:
    Unreadable: If the data holds NUL bytes, so it is binary, not text.
  """
  if b"\x00" in data[:65536]:
    raise Unreadable("it holds binary data, not text")
  try:
    return data.decode("utf-8-sig")
  except UnicodeDecodeError:
    return data.decode("cp1252", errors="replace")


def _xml(data: bytes, part: str) -> ElementTree.Element:
  """Parses one XML part of a file.

  Raises:
    Unreadable: If the part is not well-formed XML.
  """
  try:
    return ElementTree.fromstring(data)
  except ElementTree.ParseError as exc:
    raise Unreadable(f"{part} is not valid XML ({exc})") from None


def _zip(data: bytes) -> zipfile.ZipFile:
  """Opens `data` as a zip archive.

  Raises:
    Unreadable: If it is not a zip archive.
  """
  try:
    return zipfile.ZipFile(io.BytesIO(data))
  except (zipfile.BadZipFile, ValueError, OSError) as exc:
    raise Unreadable(f"it is not a zip archive ({exc})") from None


def _read(zf: zipfile.ZipFile, name: str) -> bytes:
  """Reads one member of an archive.

  Raises:
    Unreadable: If the member is missing or damaged.
  """
  try:
    return zf.read(name)
  except KeyError:
    raise Unreadable(f"{name} is missing") from None
  except (zipfile.BadZipFile, ValueError, OSError, EOFError) as exc:
    raise Unreadable(f"{name} is damaged ({exc})") from None


def _open_zip(data: bytes, depth: int = 0) -> Parsed:
  """Opens an archive and every file inside it that has a known type."""
  zf = _zip(data)
  files = [i for i in zf.infolist() if not i.is_dir()]
  if not files:
    raise Unreadable("the archive holds no files")
  try:
    bad = zf.testzip()
  except (
      zipfile.BadZipFile,
      NotImplementedError,
      ValueError,
      OSError,
      EOFError,
  ) as exc:
    raise Unreadable(f"its contents cannot be read ({exc})") from None
  if bad:
    raise Unreadable(f"{bad} inside it is damaged")
  problems = []
  for info in files:
    kind, _ = kind_of("", info.filename)
    if kind == "file" or info.file_size > MAX_MEMBER_BYTES:
      continue
    if info.file_size == 0:
      if kind != "py":  # an empty __init__.py is normal
        problems.append(f"{info.filename} inside the archive is empty")
      continue
    if kind == "zip" and depth > 0:
      continue
    try:
      inner = zf.read(info)
      if kind == "zip":
        _open_zip(inner, depth + 1)
      else:
        OPENERS[kind](inner)
    except Unreadable as exc:
      problems.append(
          f"{info.filename} inside the archive does not open as"
          f" {label(kind)}: {_short(str(exc))}"
      )
  names = [i.filename for i in files]
  return Parsed(
      summary=f"zip archive with {_count(len(files), 'file')}",
      text="\n".join(names),
      members=names,
      problems=problems,
  )


def _office_main(zf: zipfile.ZipFile, default: str, content_type: str) -> str:
  """Finds the main part of an Office file, e.g. `word/document.xml`.

  Raises:
    Unreadable: If the file is not an Office file of this kind.
  """
  names = set(zf.namelist())
  if "[Content_Types].xml" not in names:
    raise Unreadable(
        "it is a zip archive but not an Office file ([Content_Types].xml is"
        " missing)"
    )
  if default in names:
    return default
  types = _xml(_read(zf, "[Content_Types].xml"), "[Content_Types].xml")
  for override in types:
    if content_type in (override.get("ContentType") or ""):
      part = (override.get("PartName") or "").lstrip("/")
      if part in names:
        return part
  raise Unreadable(f"{default} is missing")


def _docx_paragraphs(root: ElementTree.Element) -> list[tuple[str, str]]:
  """Returns `(style, text)` for each paragraph holding text."""
  out = []
  for p in _all(root, "p"):
    bits = []
    for node in p.iter():
      if _named(node, "t"):
        bits.append(node.text or "")
      elif _named(node, "tab"):
        bits.append("\t")
      elif _named(node, "br") or _named(node, "cr"):
        bits.append("\n")
    text = "".join(bits)
    if not text.strip():
      continue
    name = _attr(_child(p, "pPr", "pStyle"), "val")
    if not name and _child(p, "pPr", "outlineLvl") is not None:
      name = "Heading"
    out.append((name, text))
  return out


def _open_docx(data: bytes) -> Parsed:
  """Opens a Word document and reads its text and headings."""
  zf = _zip(data)
  main = _office_main(zf, "word/document.xml", "wordprocessingml.document.main")
  body = _docx_paragraphs(_xml(_read(zf, main), main))
  extra = []
  for name in sorted(zf.namelist()):
    if re.fullmatch(r"word/(header|footer|footnotes|endnotes)\d*\.xml", name):
      extra += _docx_paragraphs(_xml(_read(zf, name), name))
  if not body and not extra:
    raise Unreadable("the document holds no text")
  headings = [
      text for style, text in body if re.match(r"(?i)(heading|title)", style)
  ]
  words = sum(len(text.split()) for _, text in body)
  return Parsed(
      summary=(
          f"Word document, {_count(words, 'word')},"
          f" {_count(len(headings), 'heading')}"
      ),
      text=_cap("\n".join(text for _, text in body + extra)),
      names=headings,
  )


def _open_xlsx(data: bytes) -> Parsed:
  """Opens an Excel workbook and reads its sheet names and cell text."""
  zf = _zip(data)
  main = _office_main(zf, "xl/workbook.xml", "spreadsheetml.sheet.main")
  sheets = [
      s.get("name") or "" for s in _all(_xml(_read(zf, main), main), "sheet")
  ]
  if not sheets:
    raise Unreadable("the workbook has no sheets")
  names = set(zf.namelist())
  shared = []
  if "xl/sharedStrings.xml" in names:
    root = _xml(_read(zf, "xl/sharedStrings.xml"), "xl/sharedStrings.xml")
    for si in _all(root, "si"):
      shared.append("".join(t.text or "" for t in _all(si, "t")))
  strings, values, formulas, unsaved = [], 0, 0, 0
  for name in sorted(names):
    if not re.fullmatch(r"xl/worksheets/[^/]+\.xml", name):
      continue
    for c in _all(_xml(_read(zf, name), name), "c"):
      kind, v, f = c.get("t"), _child(c, "v"), _child(c, "f")
      has_value = v is not None and (v.text or "") != ""
      if f is not None:
        formulas += 1
        unsaved += not has_value
      if kind == "inlineStr":
        strings.append("".join(t.text or "" for t in _all(c, "t")))
        values += 1
      elif has_value:
        values += 1
        if kind == "s":
          try:
            strings.append(shared[int(v.text)])
          except (ValueError, IndexError):
            raise Unreadable(
                f"a cell in {name} points to a shared string that is missing"
            ) from None
        elif kind == "str":
          strings.append(v.text or "")
  if not values and not formulas:
    raise Unreadable("the workbook has no cell values")
  warnings = []
  if unsaved:
    warnings.append(
        f"{unsaved:,} formula cells have no saved value; a reader that does"
        " not recalculate sees them as empty"
    )
  return Parsed(
      summary=(
          f"Excel workbook, {_count(len(sheets), 'sheet')}"
          f" ({', '.join(sheets)[:200]}), {_count(values, 'cell')} with values"
      ),
      text=_cap("\n".join(sheets + strings)),
      names=sheets,
      warnings=warnings,
  )


def _open_pptx(data: bytes) -> Parsed:
  """Opens a PowerPoint deck and reads its slide text."""
  zf = _zip(data)
  _office_main(zf, "ppt/presentation.xml", "presentationml.presentation.main")
  slides = sorted(
      n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)
  )
  if not slides:
    raise Unreadable("the deck has no slides")
  texts = []
  for name in slides:
    texts += [t.text or "" for t in _all(_xml(_read(zf, name), name), "t")]
  return Parsed(
      summary=f"PowerPoint deck, {_count(len(slides), 'slide')}",
      text=_cap("\n".join(texts)),
  )


def _open_odf(data: bytes) -> Parsed:
  """Opens an OpenDocument file and reads its text."""
  zf = _zip(data)
  if "content.xml" not in zf.namelist():
    raise Unreadable("content.xml is missing")
  root = _xml(_read(zf, "content.xml"), "content.xml")
  text = "\n".join(t for t in root.itertext() if t.strip())
  return Parsed(summary="OpenDocument file", text=_cap(text))


def _open_pdf(data: bytes) -> Parsed:
  """Opens a PDF, counts its pages and reads its text."""
  if b"%PDF-" not in data[:1024]:
    raise Unreadable("it does not start like a PDF (no %PDF- header)")
  if b"%%EOF" not in data[-2048:]:
    raise Unreadable("it is cut short (no %%EOF at the end)")
  if pypdf is None:
    return Parsed(summary=f"PDF, {_size(len(data))}")
  try:
    reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted and not reader.decrypt(""):
      raise Unreadable("it is encrypted with a password")
    pages = len(reader.pages)
  except Unreadable:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise Unreadable(
        f"its structure is broken ({type(exc).__name__}: {exc})"
    ) from None
  if not pages:
    raise Unreadable("it has no pages")
  texts = []
  for page in reader.pages[:MAX_PDF_PAGES]:
    try:
      texts.append(page.extract_text() or "")
    except Exception:  # pylint: disable=broad-exception-caught
      continue
  text = "\n".join(texts)
  warnings = (
      []
      if text.strip()
      else [
          "no text can be read from it; a grader that reads text sees nothing"
      ]
  )
  return Parsed(
      summary=f"PDF, {_count(pages, 'page')}",
      text=_cap(text),
      warnings=warnings,
  )


def _keys(
    value: Any, prefix: str, out: list[str], limit: int = 100_000
) -> None:
  """Collects the keys of `value` at any depth, bare and as dotted paths."""
  if len(out) >= limit:
    return
  if isinstance(value, dict):
    for key, item in value.items():
      key = str(key)
      out.append(key)
      if prefix:
        out.append(f"{prefix}.{key}")
      _keys(item, f"{prefix}.{key}" if prefix else key, out, limit)
  elif isinstance(value, list):
    for item in value[:1000]:
      _keys(item, prefix, out, limit)


def _open_json(data: bytes) -> Parsed:
  """Opens a JSON file and collects its keys."""
  text = _decode(data)
  if not text.strip():
    raise Unreadable("it holds only whitespace")
  try:
    value = json.loads(text)
  except ValueError as exc:
    raise Unreadable(f"it is not valid JSON ({exc})") from None
  keys: list[str] = []
  _keys(value, "", keys)
  size = (
      _count(len(value), "item")
      if isinstance(value, (dict, list))
      else "a value"
  )
  return Parsed(
      summary=f"JSON {type(value).__name__}, {size}",
      text=_cap(text),
      names=keys,
  )


def _open_jsonl(data: bytes) -> Parsed:
  """Opens a JSON Lines file: every non-blank line is one JSON value."""
  text = _decode(data)
  keys: list[str] = []
  count = 0
  for n, line in enumerate(text.splitlines(), 1):
    if not line.strip():
      continue
    try:
      value = json.loads(line)
    except ValueError as exc:
      raise Unreadable(f"line {n} is not valid JSON ({exc})") from None
    count += 1
    if count <= 1000:
      _keys(value, "", keys)
  if not count:
    raise Unreadable("it holds no lines")
  return Parsed(
      summary=f"JSON Lines, {_count(count, 'line')}",
      text=_cap(text),
      names=keys,
  )


def _open_csv(data: bytes) -> Parsed:
  """Opens a CSV or TSV file and reads its header row."""
  text = _decode(data)
  sample = text[:65536]
  try:
    dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
  except csv.Error:
    dialect = csv.excel_tab if "\t" in sample.split("\n", 1)[0] else csv.excel
  try:
    rows = [
        r
        for r in csv.reader(io.StringIO(text), dialect)
        if any(c.strip() for c in r)
    ]
  except csv.Error as exc:
    raise Unreadable(f"it is not valid CSV ({exc})") from None
  if not rows:
    raise Unreadable("it has no rows")
  header = [c.strip() for c in rows[0]]
  return Parsed(
      summary=(
          f"CSV, {_count(len(rows), 'row')}, {_count(len(header), 'column')}"
      ),
      text=_cap(text),
      names=header,
  )


def _open_text(data: bytes) -> Parsed:
  """Opens a plain text file such as markdown; its headings are names."""
  text = _decode(data)
  if not text.strip():
    raise Unreadable("it holds only whitespace")
  headings = [
      line.strip().lstrip("#").strip()
      for line in text.splitlines()
      if line.lstrip().startswith("#")
  ]
  return Parsed(
      summary=f"text, {_count(len(text.split()), 'word')}",
      text=_cap(text),
      names=headings,
  )


def _open_xml(data: bytes) -> Parsed:
  """Opens an XML file (including SVG)."""
  root = _xml(data, "the file")
  text = "\n".join(t for t in root.itertext() if t.strip())
  tag = root.tag.rsplit("}", 1)[-1]
  return Parsed(summary=f"XML with root <{tag}>", text=_cap(text))


def _open_py(data: bytes) -> Parsed:
  """Parses a Python script without running it."""
  text = _decode(data)
  if not text.strip():
    raise Unreadable("it holds only whitespace")
  try:
    tree = ast.parse(text)
  except SyntaxError as exc:
    raise Unreadable(f"line {exc.lineno}: {exc.msg}") from None
  names = []
  for node in tree.body:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
      names.append(node.name)
    elif isinstance(node, ast.Assign):
      names += [t.id for t in node.targets if isinstance(t, ast.Name)]
  functions = sum(
      isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
      for n in ast.walk(tree)
  )
  return Parsed(
      summary=(
          f"Python, {_count(len(text.splitlines()), 'line')},"
          f" {_count(functions, 'function')}"
      ),
      text=_cap(text),
      names=names,
  )


def _open_step(data: bytes, ifc: bool = False) -> Parsed:
  """Opens an ISO 10303-21 (STEP) file; IFC models are STEP files too."""
  text = data.decode("utf-8", errors="replace")
  if not text.lstrip("\ufeff \t\r\n").upper().startswith("ISO-10303-21;"):
    raise Unreadable("it does not start with ISO-10303-21;")
  upper = text.upper()
  for marker in ("HEADER;", "DATA;", "ENDSEC;"):
    if marker not in upper:
      raise Unreadable(f"its {marker} line is missing")
  if not re.search(r"END-ISO-10303-21;\s*$", text):
    raise Unreadable(
        "it is cut short (END-ISO-10303-21; is missing at the end)"
    )
  schema = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']*)'", text, re.IGNORECASE)
  schema_name = schema.group(1) if schema else ""
  if ifc and "IFC" not in schema_name.upper():
    raise Unreadable("its FILE_SCHEMA names no IFC schema")
  entities = re.findall(
      r"^\s*#\d+\s*=\s*([A-Za-z0-9_]+)\s*\(", text, re.MULTILINE
  )
  if not entities:
    raise Unreadable("its DATA section holds no entities")
  counts = collections.Counter(e.upper() for e in entities)
  what = "IFC model" if ifc else "STEP file"
  return Parsed(
      summary=(
          f"{what} ({schema_name or 'no schema'}),"
          f" {_count(len(entities), 'entity', 'entities')}"
      ),
      text=_cap(text),
      names=list(counts),
  )


def _open_dxf(data: bytes) -> Parsed:
  """Opens a DXF drawing and collects its layers, entity types and text."""
  if data.startswith(b"AutoCAD Binary DXF"):
    if b"EOF" not in data[-64:]:
      raise Unreadable("it is cut short (no EOF at the end)")
    return Parsed(summary=f"binary DXF, {_size(len(data))}")
  lines = data.decode("utf-8", errors="replace").splitlines()
  if len(lines) < 4:
    raise Unreadable("it is too short to be a DXF drawing")
  pairs = []
  for i in range(0, len(lines) - 1, 2):
    code = lines[i].strip()
    if not re.fullmatch(r"-?\d+", code):
      raise Unreadable(
          f"line {i + 1} should be a group code but holds {code[:30]!r}"
      )
    pairs.append((int(code), lines[i + 1].strip()))
  if (0, "SECTION") not in pairs:
    raise Unreadable("it has no SECTION")
  if not pairs or pairs[-1] != (0, "EOF"):
    raise Unreadable("it is cut short (it does not end with 0/EOF)")
  layers, kinds, texts, section, entities = set(), set(), [], "", 0
  previous = ""
  for code, value in pairs:
    if code == 2 and previous == "SECTION":
      section = value
    if code == 0:
      previous = value
      if section == "ENTITIES" and value not in ("SECTION", "ENDSEC", "EOF"):
        entities += 1
        kinds.add(value)
    elif code == 8:
      layers.add(value)
    elif code in (1, 3):
      texts.append(value)
  if not entities:
    raise Unreadable("its ENTITIES section is empty")
  return Parsed(
      summary=(
          f"DXF drawing, {_count(entities, 'entity', 'entities')}"
          f" on {_count(len(layers), 'layer')}"
      ),
      text=_cap("\n".join(texts + sorted(layers))),
      names=sorted(layers | kinds),
  )


def _open_png(data: bytes) -> Parsed:
  """Checks a PNG image's signature and that it ends with IEND."""
  if not data.startswith(b"\x89PNG\r\n\x1a\n"):
    raise Unreadable("it does not start with the PNG signature")
  if b"IEND" not in data[-32:]:
    raise Unreadable("it is cut short (no IEND chunk at the end)")
  width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(
      data[20:24], "big"
  )
  return Parsed(summary=f"PNG image, {width} x {height}")


def _open_jpeg(data: bytes) -> Parsed:
  """Checks a JPEG image's start and end markers."""
  if not data.startswith(b"\xff\xd8"):
    raise Unreadable("it does not start with the JPEG marker")
  if b"\xff\xd9" not in data[-64:]:
    raise Unreadable("it is cut short (no end marker)")
  return Parsed(summary=f"JPEG image, {_size(len(data))}")


def _open_fcstd(data: bytes) -> Parsed:
  """Opens a FreeCAD file: a zip archive holding Document.xml."""
  zf = _zip(data)
  if "Document.xml" not in zf.namelist():
    raise Unreadable("Document.xml is missing")
  root = _xml(_read(zf, "Document.xml"), "Document.xml")
  objects = [o.get("name") or "" for o in root.iter("Object")]
  labels = [
      p.find("String").get("value") or ""
      for p in root.iter("Property")
      if p.get("name") == "Label" and p.find("String") is not None
  ]
  return Parsed(
      summary=f"FreeCAD file, {_count(len(set(objects)), 'object')}",
      text=_cap("\n".join(objects + labels)),
      names=objects + labels,
  )


OPENERS: dict[str, Callable[[bytes], Parsed]] = {
    "zip": _open_zip,
    "docx": _open_docx,
    "xlsx": _open_xlsx,
    "pptx": _open_pptx,
    "odf": _open_odf,
    "pdf": _open_pdf,
    "json": _open_json,
    "jsonl": _open_jsonl,
    "csv": _open_csv,
    "text": _open_text,
    "xml": _open_xml,
    "py": _open_py,
    "ifc": lambda data: _open_step(data, ifc=True),
    "step": _open_step,
    "dxf": _open_dxf,
    "png": _open_png,
    "jpeg": _open_jpeg,
    "fcstd": _open_fcstd,
}

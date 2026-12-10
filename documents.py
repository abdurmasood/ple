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

"""Reads a document in the task's container for the agent (issue 4).

The agent's `read_document` tool (task-tools.ts) posts to the relay route
`tools/read`. The harness copies the file out of the task's container
(`gate.Gate.fetch`, in parts when it is over 10 MB), opens it here with its own
packages and returns its text: a PDF page by page (pypdfium2), an Excel workbook
sheet by sheet with row numbers (openpyxl, or xlrd for .xls), a PowerPoint deck
slide by slide, and a Word document, an email (.eml) or a text file in parts. So
the agent can read documents in a container without PDF or Office software, and
nothing is written there. A call returns at most `MAX_CHARS` characters and
says how to ask for the rest.

`open_document` works on bytes alone, so other parts of the harness can reuse it
for a file's text.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import email
import email.policy
import html.parser
import io
import posixpath
import re
import threading
from typing import Any, Callable

import deliverables
import gate
import installed

try:
  import openpyxl  # pylint: disable=g-import-not-at-top
except ImportError:  # the tests of other parts may run without it
  openpyxl = None
try:
  import pypdfium2  # pylint: disable=g-import-not-at-top
except ImportError:
  pypdfium2 = None
try:
  import xlrd  # pylint: disable=g-import-not-at-top
except ImportError:
  xlrd = None

# What one call returns at most, about 6,000 tokens: what stays in the
# conversation, and is sent again with every later model call.
MAX_CHARS = 24_000
# Word documents, emails and text files come in parts of at most this size.
PART_CHARS = 8_000
# Excel columns listed above a sheet's rows, at most.
MAX_COLUMNS = 60
IMAGES = frozenset(".png .jpg .jpeg .gif .webp .bmp .tif .tiff".split())
SUPPORTED = (
    "PDF, Word (.docx), Excel (.xlsx, .xls), PowerPoint (.pptx), email (.eml)"
    " and text files"
)
# pdfium is not thread-safe: one document at a time (views.py shares it).
PDFIUM = threading.Lock()


class Unreadable(Exception):
  """The file cannot be read as the document it claims to be."""


@dataclasses.dataclass
class Document:
  """An opened document, as units: pages, slides, sheets or parts."""

  kind: str  # e.g. "PDF"
  unit: str  # "page", "slide", "sheet" or "part"
  count: int
  # the text of unit n (1-based): its label, e.g. "page 3", and its text
  get: Callable[[int], tuple[str, str]]
  names: list[str] = dataclasses.field(default_factory=list)  # sheet names
  notes: list[str] = dataclasses.field(default_factory=list)
  close: Callable[[], None] | None = None


# Opening each kind of file.


def _clean(text: str) -> str:
  """Normalizes line ends and drops control characters but tabs and newlines."""
  text = text.replace("\r\n", "\n").replace("\r", "\n")
  return re.sub(r"[\x00-\x08\x0b-\x1f\x7f\ufffe\uffff]", "", text)


def _split(text: str, size: int = PART_CHARS) -> list[str]:
  """Cuts `text` into parts of at most `size` characters, at line ends."""
  parts, current = [], ""
  for line in text.splitlines(keepends=True):
    while len(line) > size:  # a single very long line
      if current:
        parts.append(current)
        current = ""
      parts.append(line[:size])
      line = line[size:]
    if len(current) + len(line) > size:
      parts.append(current)
      current = ""
    current += line
  if current.strip() or not parts:
    parts.append(current)
  return parts


def text_document(
    kind: str, text: str, notes: list[str] | None = None
) -> Document:
  """A document read as text, in parts (cad.py reuses it for its reports)."""
  parts = _split(text.strip("\n") + "\n")
  return Document(
      kind, "part", len(parts), lambda n: (f"part {n}", parts[n - 1]),
      notes=notes or [],
  )


def _pdf(data: bytes) -> Document:
  """A PDF, page by page."""
  if pypdfium2 is None:
    raise Unreadable("the harness has no PDF reader (pypdfium2)")
  try:
    pdf = pypdfium2.PdfDocument(data)
    count = len(pdf)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    message = str(exc)
    if "password" in message.lower():
      raise Unreadable("it is encrypted with a password") from None
    raise Unreadable(f"it does not open as a PDF ({message[:200]})") from None

  def get(n: int) -> tuple[str, str]:
    page = pdf[n - 1]
    try:
      textpage = page.get_textpage()
      text = _clean(textpage.get_text_range())
      textpage.close()
    finally:
      page.close()
    if len(text.strip()) < 3:
      return f"page {n} (no text: it may be a scan or a drawing)", ""
    return f"page {n}", text

  return Document("PDF", "page", count, get, close=pdf.close)


def _para_text(p) -> str:
  """The text of one Word paragraph: its runs, tabs and line breaks."""
  bits = []
  for node in p.iter():
    if deliverables._named(node, "t"):  # pylint: disable=protected-access
      bits.append(node.text or "")
    elif deliverables._named(node, "tab"):  # pylint: disable=protected-access
      bits.append("\t")
    elif deliverables._named(node, "br") or deliverables._named(node, "cr"):  # pylint: disable=protected-access
      bits.append("\n")
  return "".join(bits)


def _para_line(p) -> str:
  """A Word paragraph as a line, with `#` for a heading and `-` for a list."""
  text = _para_text(p).strip()
  if not text:
    return ""
  style = deliverables._attr(deliverables._child(p, "pPr", "pStyle"), "val")  # pylint: disable=protected-access
  level = deliverables._attr(deliverables._child(p, "pPr", "outlineLvl"), "val")  # pylint: disable=protected-access
  heading = re.fullmatch(r"(?i)heading\s*(\d)", style)
  if re.fullmatch(r"(?i)title", style):
    return f"# {text}"
  if heading or level.isdigit():
    depth = int(heading[1]) if heading else int(level) + 1
    return f"{'#' * min(max(depth, 1), 6)} {text}"
  if deliverables._child(p, "pPr", "numPr") is not None:  # pylint: disable=protected-access
    return f"- {text}"
  return text


def _word_blocks(node, out: list[str]) -> None:
  """Appends the paragraphs and tables under `node`, in document order."""
  named = deliverables._named  # pylint: disable=protected-access
  for child in node:
    if named(child, "p"):
      line = _para_line(child)
      if line:
        out.append(line)
    elif named(child, "tbl"):
      rows = []
      for tr in (c for c in child if named(c, "tr")):
        cells = [
            " ".join(
                _para_text(p).strip() for p in deliverables._all(tc, "p")  # pylint: disable=protected-access
            ).strip()
            for tc in tr
            if named(tc, "tc")
        ]
        if any(cells):
          rows.append("| " + " | ".join(cells) + " |")
      if rows:
        out += [""] + rows + [""]
    elif named(child, "sdt"):
      content = deliverables._child(child, "sdtContent")  # pylint: disable=protected-access
      if content is not None:
        _word_blocks(content, out)


def _word_part(zf, name: str) -> list[str]:
  """The paragraph texts of one extra part, e.g. a header."""
  root = deliverables._xml(deliverables._read(zf, name), name)  # pylint: disable=protected-access
  out: list[str] = []
  for p in deliverables._all(root, "p"):  # pylint: disable=protected-access
    text = _para_text(p).strip()
    if text:
      out.append(text)
  return out


def _docx(data: bytes) -> Document:
  """A Word document: body, then headers, footers, notes and comments."""
  zf = deliverables._zip(data)  # pylint: disable=protected-access
  main = deliverables._office_main(  # pylint: disable=protected-access
      zf, "word/document.xml", "wordprocessingml.document.main"
  )
  root = deliverables._xml(deliverables._read(zf, main), main)  # pylint: disable=protected-access
  body = deliverables._child(root, "body")  # pylint: disable=protected-access
  blocks: list[str] = []
  if body is not None:
    _word_blocks(body, blocks)
  names = sorted(zf.namelist())
  for title, pattern in (
      ("Headers", r"word/header\d*\.xml"),
      ("Footers", r"word/footer\d*\.xml"),
      ("Footnotes", r"word/footnotes\.xml"),
      ("Endnotes", r"word/endnotes\.xml"),
  ):
    seen: list[str] = []
    for name in names:
      if re.fullmatch(pattern, name):
        seen += [t for t in _word_part(zf, name) if t not in seen]
    if seen:
      blocks += ["", f"[{title}]"] + seen
  if "word/comments.xml" in names:
    root = deliverables._xml(  # pylint: disable=protected-access
        deliverables._read(zf, "word/comments.xml"), "word/comments.xml"  # pylint: disable=protected-access
    )
    comments = []
    for c in deliverables._all(root, "comment"):  # pylint: disable=protected-access
      text = " ".join(
          _para_text(p).strip() for p in deliverables._all(c, "p")  # pylint: disable=protected-access
      ).strip()
      if text:
        who = deliverables._attr(c, "author")  # pylint: disable=protected-access
        comments.append(f"{who}: {text}" if who else text)
    if comments:
      blocks += ["", "[Comments]"] + comments
  text = "\n".join(blocks).strip()
  if not text:
    raise Unreadable("the document holds no text")
  return text_document("Word document", text)


def _rels(zf, part: str) -> dict[str, str]:
  """A part's relationships: id to the target's path in the archive."""
  folder, name = posixpath.split(part)
  path = posixpath.join(folder, "_rels", name + ".rels")
  if path not in zf.namelist():
    return {}
  root = deliverables._xml(deliverables._read(zf, path), path)  # pylint: disable=protected-access
  out = {}
  for rel in root:
    target = rel.get("Target") or ""
    if rel.get("TargetMode") == "External" or not target:
      continue
    if target.startswith("/"):
      out[rel.get("Id") or ""] = target.lstrip("/")
    else:
      out[rel.get("Id") or ""] = posixpath.normpath(
          posixpath.join(folder, target)
      )
  return out


def _slide_lines(zf, part: str) -> list[str]:
  """The paragraphs of one slide or notes page."""
  root = deliverables._xml(deliverables._read(zf, part), part)  # pylint: disable=protected-access
  named = deliverables._named  # pylint: disable=protected-access
  # paragraphs, or the bare text runs of a file without any
  groups = deliverables._all(root, "p") or [root]  # pylint: disable=protected-access
  out = []
  for p in groups:
    text = "".join(n.text or "" for n in p.iter() if named(n, "t")).strip()
    if text:
      out.append(text)
  return out


def _pptx(data: bytes) -> Document:
  """A PowerPoint deck, slide by slide, with each slide's notes."""
  zf = deliverables._zip(data)  # pylint: disable=protected-access
  main = deliverables._office_main(  # pylint: disable=protected-access
      zf, "ppt/presentation.xml", "presentationml.presentation.main"
  )
  rels = _rels(zf, main)
  pres = deliverables._xml(deliverables._read(zf, main), main)  # pylint: disable=protected-access
  slides = [
      rels[rid]
      for rid in (
          deliverables._attr(s, "id")  # pylint: disable=protected-access
          for s in deliverables._all(pres, "sldId")  # pylint: disable=protected-access
      )
      if rid in rels
  ]
  if not slides:
    slides = sorted(
        (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
        key=lambda n: int(re.findall(r"\d+", n)[-1]),
    )
  if not slides:
    raise Unreadable("the deck has no slides")

  def get(n: int) -> tuple[str, str]:
    part = slides[n - 1]
    lines = _slide_lines(zf, part)
    notes = [
        t
        for target in _rels(zf, part).values()
        if "notesSlide" in target and target in zf.namelist()
        for t in _slide_lines(zf, target)
        if not t.isdigit()  # the slide number placeholder
    ]
    if notes:
      lines += ["[Notes]"] + notes
    return f"slide {n}", "\n".join(lines)

  return Document("PowerPoint deck", "slide", len(slides), get)


def _cell(value: Any) -> str:
  """An Excel value as text: numbers to 12 digits, dates in ISO form."""
  if value is None:
    return ""
  if isinstance(value, bool):
    return "TRUE" if value else "FALSE"
  if isinstance(value, float):
    return f"{value:.12g}"
  if isinstance(value, datetime.datetime):
    text = value.isoformat(sep=" ")
    return text[:-9] if text.endswith(" 00:00:00") else text
  if isinstance(value, (datetime.date, datetime.time)):
    return value.isoformat()
  return str(value).replace("\r\n", " ").replace("\n", " ")


def _column(n: int) -> str:
  """The letters of column `n` (1-based): 1 is A, 27 is AA."""
  letters = ""
  while n:
    n, rest = divmod(n - 1, 26)
    letters = chr(65 + rest) + letters
  return letters


def _sheet_text(rows, first_row: int, wanted: tuple[int, int] | None) -> str:
  """Sheet rows as `row N: a | b | c` lines, below a line of column letters.

  Args:
    rows: For each row, its cells' texts, from column A.
    first_row: The number of the first row.
    wanted: The first and last row to show (inclusive), or `None` for all.

  Returns:
    The lines, or "(no values)".
  """
  lines, width = [], 0
  for number, cells in enumerate(rows, start=first_row):
    if wanted and not wanted[0] <= number <= wanted[1]:
      continue
    while cells and not cells[-1]:
      cells = cells[:-1]
    if not cells:
      continue
    width = max(width, len(cells))
    lines.append(f"row {number}: " + " | ".join(cells))
  if not lines:
    return "(no values in these rows)" if wanted else "(no values)"
  shown = min(width, MAX_COLUMNS)
  head = "columns: " + " | ".join(_column(c) for c in range(1, shown + 1))
  return "\n".join([head + (" ..." if width > shown else "")] + lines)


def _xlsx(data: bytes, rows: tuple[int, int] | None, formulas: bool) -> Document:
  """An Excel workbook, sheet by sheet, with saved values (and formulas)."""
  if openpyxl is None:
    raise Unreadable("the harness has no Excel reader (openpyxl)")
  try:
    values = openpyxl.load_workbook(
        io.BytesIO(data), read_only=True, data_only=True
    )
    sources = openpyxl.load_workbook(
        io.BytesIO(data), read_only=True, data_only=False
    )
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise Unreadable(f"it does not open as a workbook ({exc})"[:300]) from None
  sheets = values.worksheets
  if not sheets:
    raise Unreadable("the workbook has no worksheets")
  doc = Document(
      "Excel workbook", "sheet", len(sheets), lambda n: ("", ""),
      names=[ws.title for ws in sheets],
  )

  def get(n: int) -> tuple[str, str]:
    ws, src = sheets[n - 1], sources.worksheets[n - 1]
    unsaved = 0
    out = []
    for vals, srcs in zip(
        ws.iter_rows(values_only=True), src.iter_rows(values_only=True)
    ):
      cells = []
      for value, source in zip(vals, srcs):
        formula = source if isinstance(source, str) and source[:1] == "=" else ""
        text = _cell(value)
        if formula and value is None:
          unsaved += 1
          text = formula
        elif formula and formulas:
          text = f"{text} [{formula}]"
        cells.append(text)
      out.append(cells)
    label = f"sheet {n}: {ws.title}"
    if getattr(ws, "sheet_state", "visible") != "visible":
      label += " (hidden)"
    text = _sheet_text(out, 1, rows)
    if unsaved:
      text += (
          f"\n({unsaved} formula cell{'s' if unsaved != 1 else ''} had no saved"
          " value, so the formula is shown)"
      )
    return label, text

  doc.get = get
  if not formulas:
    doc.notes.append("formulas: true shows each cell's formula with its value")
  return doc


def _xls(data: bytes, rows: tuple[int, int] | None) -> Document:
  """An Excel 97-2003 workbook, sheet by sheet."""
  if xlrd is None:
    raise Unreadable("the harness has no .xls reader (xlrd)")
  try:
    book = xlrd.open_workbook(file_contents=data)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise Unreadable(f"it does not open as a workbook ({exc})"[:300]) from None

  def get(n: int) -> tuple[str, str]:
    sheet = book.sheet_by_index(n - 1)
    out = []
    for r in range(sheet.nrows):
      cells = []
      for c in range(sheet.ncols):
        cell = sheet.cell(r, c)
        if cell.ctype == xlrd.XL_CELL_DATE:
          try:
            cells.append(
                _cell(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode))
            )
          except Exception:  # pylint: disable=broad-exception-caught
            cells.append(_cell(cell.value))
        elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
          cells.append(_cell(bool(cell.value)))
        elif cell.ctype == xlrd.XL_CELL_ERROR:
          cells.append(xlrd.error_text_from_code.get(cell.value, "#ERROR"))
        else:
          cells.append(_cell(cell.value))
      out.append(cells)
    return f"sheet {n}: {sheet.name}", _sheet_text(out, 1, rows)

  names = book.sheet_names()
  return Document("Excel 97-2003 workbook", "sheet", len(names), get, names=names)


class _HTMLText(html.parser.HTMLParser):
  """Collects an HTML body's text, one line per block."""

  BLOCKS = frozenset("p div br li tr h1 h2 h3 h4 h5 h6 table ul ol".split())

  def __init__(self):
    super().__init__()
    self.bits: list[str] = []
    self.skip = 0

  def handle_starttag(self, tag, attrs):
    if tag in ("script", "style"):
      self.skip += 1
    elif tag in self.BLOCKS:
      self.bits.append("\n")
    elif tag in ("td", "th"):
      self.bits.append(" | ")

  def handle_endtag(self, tag):
    if tag in ("script", "style"):
      self.skip = max(0, self.skip - 1)

  def handle_data(self, data):
    if not self.skip:
      self.bits.append(data)

  def text(self) -> str:
    lines = (" ".join(line.split()) for line in "".join(self.bits).splitlines())
    return "\n".join(line for line in lines if line)


def _eml(data: bytes) -> Document:
  """An email: its headers, its text and a list of its attachments."""
  msg = email.message_from_bytes(data, policy=email.policy.default)
  head = [
      f"{name}: {msg[name]}"
      for name in ("From", "To", "Cc", "Date", "Subject")
      if msg[name]
  ]
  if not head:
    raise Unreadable("it has no email headers")
  body = ""
  part = msg.get_body(preferencelist=("plain", "html"))
  if part is not None:
    try:
      body = part.get_content()
    except Exception:  # pylint: disable=broad-exception-caught
      body = (part.get_payload(decode=True) or b"").decode(
          "utf-8", errors="replace"
      )
    if part.get_content_type() == "text/html":
      parser = _HTMLText()
      parser.feed(body)
      body = parser.text()
  attachments = []
  for item in msg.iter_attachments():
    size = len(item.get_payload(decode=True) or b"")
    attachments.append(
        f"{item.get_filename() or '(no name)'} ({item.get_content_type()},"
        f" {deliverables._size(size)})"  # pylint: disable=protected-access
    )
  lines = head + ["", _clean(body).strip() or "(no text)"]
  if attachments:
    lines += ["", "[Attachments]"] + attachments
  return text_document("email", "\n".join(lines))


def _text(data: bytes) -> Document:
  """A text file, in parts."""
  try:
    text = deliverables._decode(data)  # pylint: disable=protected-access
  except deliverables.Unreadable as exc:
    raise Unreadable(str(exc)) from None
  return text_document("text file", _clean(text))


def open_document(
    name: str,
    data: bytes,
    *,
    rows: tuple[int, int] | None = None,
    formulas: bool = False,
) -> Document:
  """Opens a document from its bytes, by its extension or its content.

  Args:
    name: The file's name or path, for its extension.
    data: Its bytes.
    rows: Excel only: the first and last row to show, or `None` for all.
    formulas: Excel only: show each formula next to its saved value.

  Returns:
    The document, as units.

  Raises:
    Unreadable: If it is not a kind of file this reads, or it is damaged.
  """
  ext = posixpath.splitext(name.lower())[1]
  if not data:
    raise Unreadable("the file is empty")
  if ext in IMAGES:
    raise Unreadable("it is an image: the read tool shows images")
  try:
    if ext == ".pdf" or data[:5] == b"%PDF-":
      return _pdf(data)
    if ext == ".xls" or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
      if ext in (".doc", ".ppt", ".msg"):
        raise Unreadable(
            f"it is an old binary Office file ({ext}), which this does not read"
        )
      return _xls(data, rows)
    if data[:2] == b"PK":
      names = set(deliverables._zip(data).namelist())  # pylint: disable=protected-access
      if ext in (".docx", ".docm", ".dotx") or "word/document.xml" in names:
        return _docx(data)
      if ext in (".xlsx", ".xlsm", ".xltx") or "xl/workbook.xml" in names:
        return _xlsx(data, rows, formulas)
      if ext in (".pptx", ".pptm") or "ppt/presentation.xml" in names:
        return _pptx(data)
      raise Unreadable(
          "it is a zip archive, not a document; list it with Python's zipfile"
      )
    if ext == ".eml":
      return _eml(data)
    return _text(data)
  except deliverables.Unreadable as exc:
    raise Unreadable(str(exc)) from None
  except Unreadable as exc:
    if "binary" in str(exc):
      raise Unreadable(f"{exc}; read_document reads {SUPPORTED}") from None
    raise


# Choosing what to show.


def _span(text: str, what: str) -> tuple[int | None, int | None]:
  """Reads "3", "2-5", "10-" or "-4" as first and last numbers."""
  match = re.fullmatch(r"\s*(\d*)\s*(-?)\s*(\d*)\s*", text)
  if not match or not (match[1] or match[3]):
    raise ValueError(f'{what} "{text}" is not a number or a range like "2-5"')
  first = int(match[1]) if match[1] else None
  last = int(match[3]) if match[3] else None
  if not match[2]:
    last = first
  return first, last


def select(spec: str | None, doc: Document) -> list[int]:
  """The units `spec` asks for, e.g. "2-5", "1,4", "10-" or a sheet's name.

  Raises:
    ValueError: If it asks for none of the document's units.
  """
  if not spec or not str(spec).strip():
    return list(range(1, doc.count + 1))
  wanted: list[int] = []
  for token in str(spec).split(","):
    token = token.strip()
    if not token:
      continue
    try:
      first, last = _span(token, "pages")
    except ValueError:
      by_name = [
          i for i, name in enumerate(doc.names, 1)
          if name.strip().lower() == token.lower()
      ]
      if not by_name and doc.names:
        raise ValueError(
            f'no {doc.unit} is named "{token}": they are'
            f" {', '.join(doc.names)}"
        ) from None
      if not by_name:
        raise
      first = last = by_name[0]
    else:
      first, last = first or 1, min(last or doc.count, doc.count)
      if first > doc.count:
        raise ValueError(
            f"{doc.unit} {first} is past the end: it has {doc.count}"
            f" {doc.unit}{'s' if doc.count != 1 else ''}"
            + (f" ({', '.join(doc.names)})" if doc.names else "")
        )
    wanted += [n for n in range(first, last + 1) if n not in wanted]
  if not wanted:
    raise ValueError(f'"{spec}" names no {doc.unit} of this file')
  return wanted


def row_span(spec: str | None) -> tuple[int, int] | None:
  """Excel rows, e.g. "200-400" or "50-"; `None` for every row."""
  if not spec or not str(spec).strip():
    return None
  first, last = _span(str(spec), "rows")
  return first or 1, last or 10**9


def _ranges(numbers: list[int]) -> str:
  """Numbers as ranges, e.g. `1-3, 7`."""
  out, start = [], None
  for i, n in enumerate(numbers):
    if start is None:
      start = n
    if i + 1 == len(numbers) or numbers[i + 1] != n + 1:
      out.append(str(start) if start == n else f"{start}-{n}")
      start = None
  return ", ".join(out)


def render(
    path: str, doc: Document, size: int, pages: str | None = None
) -> str:
  """The text of the asked-for units, within `MAX_CHARS`, and what is left.

  Args:
    path: The file's path, as the agent gave it.
    doc: The opened document.
    size: The file's size in bytes.
    pages: Which units, as the agent asked (see `select`).

  Returns:
    A header line, then each unit under a `--- page 3 ---` line.

  Raises:
    ValueError: If `pages` asks for none of the document's units.
  """
  wanted = select(pages, doc)
  blocks, used, shown, cut = [], 0, [], ""
  for n in wanted:
    label, text = doc.get(n)
    block = f"--- {label} ---\n{text.strip()}\n"
    if shown and used + len(block) > MAX_CHARS:
      break
    if len(block) > MAX_CHARS:  # one unit alone is too long: cut it
      kept = block[:MAX_CHARS].rsplit("\n", 1)[0] + "\n"
      after = block[len(kept) :].lstrip("\n")
      row = re.match(r"row (\d+):", after)
      if row:
        cut = (
            f" {label.split(':')[0].capitalize()} was cut after row"
            f" {int(row[1]) - 1}: for the rest, call again with pages \"{n}\""
            f" and rows \"{row[1]}-\"."
        )
      else:
        cut = (
            f" {label.split(' (')[0].capitalize()} was cut at"
            f" {len(kept):,} characters."
        )
      block = kept + "[cut]\n"
    blocks.append(block)
    used += len(block)
    shown.append(n)
  plural = "s" if doc.count != 1 else ""
  head = (
      f"{path}: {doc.kind}, {doc.count} {doc.unit}{plural}"
      + (f" ({', '.join(doc.names)})" if doc.names else "")
      + f", {deliverables._size(size)}."  # pylint: disable=protected-access
  )
  if len(shown) < doc.count:
    head += f" Showing {doc.unit}{'s' if len(shown) != 1 else ''} {_ranges(shown)}."
  rest = [n for n in wanted if n not in shown]
  if rest:
    head += f' For the rest, call again with pages "{_ranges(rest)}".'
  head += cut
  if doc.notes:
    head += " (" + "; ".join(doc.notes) + ")"
  return head + "\n\n" + "\n".join(blocks)


def read_text(
    path: str,
    data: bytes,
    pages: str | None = None,
    rows: str | None = None,
    formulas: bool = False,
) -> tuple[str, str]:
  """Opens a file's bytes and renders the asked-for part, for the agent.

  Returns:
    The text, and a short summary for the log.

  Raises:
    Unreadable: If the file cannot be read.
    ValueError: If `pages` or `rows` is not understood.
  """
  span = row_span(rows)
  with PDFIUM:
    doc = open_document(path, data, rows=span, formulas=formulas)
    try:
      text = render(path, doc, len(data), pages)
    finally:
      if doc.close is not None:
        doc.close()
  return text, f"{doc.kind}, {doc.count} {doc.unit}(s), {len(text):,} characters"


def routes(checks: gate.Gate) -> dict[str, Any]:
  """The relay route of the `read_document` tool, for `gate.GateRelay`."""

  async def read(fields: dict[str, Any]) -> dict[str, Any]:
    path = str(fields.get("path") or "").strip()
    if not path:
      return {"ok": False, "error": "give the path of the file to read"}
    try:
      data, reason = await checks.fetch(path)
      if data is None:
        if reason.startswith(gate.TOO_LARGE):
          reason = "it is too large for the harness to copy"
        raise Unreadable(reason or "there is no file there")
      text, summary = await asyncio.to_thread(
          read_text,
          path,
          data,
          fields.get("pages"),
          fields.get("rows"),
          bool(fields.get("formulas")),
      )
    except (Unreadable, ValueError) as exc:
      await installed.log(checks.session, f"read {path}: failed: {exc}"[:500])
      return {"ok": False, "error": f"{path}: {exc}"}
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await installed.log(
          checks.session, f"read {path}: failed: {type(exc).__name__}: {exc}"[:500]
      )
      return {
          "ok": False,
          "error": f"{path} could not be read ({type(exc).__name__}: {exc})"[:500],
      }
    await installed.log(checks.session, f"read {path}: {summary}"[:500])
    return {"ok": True, "text": text}

  return {"tools/read": read}

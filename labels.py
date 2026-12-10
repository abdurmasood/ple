"""The file list: what each project file is, before the agent cites it (issue 3).

Agents cite stale or unrelated files: a mesh log from another run, a revision
that a later one replaced, a data set from another project. Nothing made them
check what a file is. So before the main work starts, the harness builds a
list with one row per file in the workspace, in three steps:

1. The scan, with no model (`FileList.scan`). Each file is copied out of the
   task container and turned into text here, with the harness's own packages
   (`documents.open_document`). Its row gets its type and size, label-like lines
   from its start and its end (title, project, revision, date, status), the
   files that name it ("mentioned in"), and files with a similar name or text
   ("look-alikes"). The text of each PDF, Office or email file is written to
   `TEXT` in the task container's /tmp, for the agent to search.
2. The helper (`FileList.label`): a separate Pi process on the same model,
   reading only, like the reviewer (`label-tools.ts`). It fills in what each
   file is, its date, version, project and author, whether it was replaced, and
   a flag. It never guesses: "not stated", or "(from the file name)". It has a
   token cap (`HELPER_TOKENS`) and a time cap (`helper_seconds`). As each
   reply re-sends the conversation, the cap allows only a few replies, so it
   first reports every file from its row, then opens the files that matter
   most; if it reports nothing in its first replies it is told to (`Limit`).
3. The list goes to `LIST` in the container's /tmp, and the agent's system
   prompt says to check a file's row before citing it (`agent_note`).

After the agent stops and the gate has passed, `FileList.remind` sends one
message, at most: the deliverables' citations of files whose row says
replaced, another project, a draft or look-alikes, and relevant files the
agent never opened. It never blocks the run.

Nothing is written to the workspace: the list and the texts live in /tmp,
under a hidden folder the gate's listing skips. A failure here never costs the
task: it is logged and the agent works without the list. Every step is logged
as a `labels:` line. It is off unless `LABELS=on` is set, and `LABELS=basic`
keeps the scan and skips the helper.

Nothing here knows any task: the rules are about file names, dates, revision
words and text likeness, the same for every task.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import heapq
import io
import math
import os
import posixpath
import re
import shlex
import sys
import time
import zipfile
import zlib
from typing import Any, Callable

import deliverables
import documents
import gate
import taskbridge

# Where the list and the texts go in the task container. Hidden, so the
# gate's workspace listing skips it even if a link in the workspace points
# at /tmp.
DIR = "/tmp/.harness-files"
LIST = f"{DIR}/files.md"
TEXT = f"{DIR}/text"


def _env_number(name: str, default: float) -> float:
  """A number from the environment; a bad value must not stop the harness."""
  try:
    return float(os.environ.get(name) or default)
  except ValueError:
    return default


# on: scan and helper; basic: scan only; off: nothing. Off by default: in the
# Carbon test round the fire-test memo still cited a run identifier that does
# not exist (rubric point 38) with all 50 files labelled, and the helper cost
# about 0.3M tokens and up to 11 minutes a task.
MODE = os.environ.get("LABELS", "off").strip().lower()
# The helper's tokens, input and output, all its turns together.
HELPER_TOKENS = int(_env_number("LABELS_TOKENS", 250_000))
# The helper's time: at most this many seconds, and at most this share of
# the run. With less run time than HELPER_MIN_RUN_SEC there is no helper.
HELPER_MAX_SEC = _env_number("LABELS_HELPER_SEC", 600)
HELPER_SHARE = 0.08
HELPER_MIN_RUN_SEC = 1200
# Seconds past its cap before a helper that did not stop is killed.
HELPER_GRACE_SEC = 60
# The helper is told to report when this share of a cap is used.
HELPER_WARN = 0.8
# A helper that has made this many replies with tool calls and reported
# nothing yet is told to report from the rows at once. On Carbon, two of four
# helpers spent their whole budget opening files and reported nothing: each
# reply re-sends the conversation, so the cap allows only 6 to 8 replies.
HELPER_NUDGE_REPLIES = 2
# Prompts sent to the helper in all: the first, and reminders of the files
# left while it has budget.
HELPER_PROMPTS = 3
TOOLS = ("read", "bash", "report_labels")
# The scan's time: at most this many seconds, and this share of the run.
SCAN_MAX_SEC = _env_number("LABELS_SCAN_SEC", 300)
SCAN_SHARE = 0.05
# What the scan reads: files of one read (10 MB) or less, at most MAX_READ
# of them and MAX_BYTES in all. Larger files get a row without labels.
MAX_READ = 500
MAX_BYTES = 300_000_000
ONE_READ = 10_000_000
READS_AT_ONCE = 4
CONVERT_TIMEOUT_SEC = 60
# Text kept of one file, and written to the container in all.
MAX_TEXT = 2_000_000
MAX_TEXT_WRITTEN = 100_000_000
# Label lines: searched in the first and last lines of the text.
EDGE_LINES = 40
MAX_LABELS_START = 5
MAX_LABELS_END = 4
MAX_LABEL = 160
# Look-alikes: at most this many on a row. A name group bigger than SERIES
# is a series (drawing sheets, daily logs), not versions of one file.
MAX_LOOKALIKES = 5
SERIES = 6
SKETCH = 128  # hashes kept per file to compare texts
SIMILAR = 0.5  # share of word triples two texts must share
MIN_SHINGLES = 30
MAX_MENTIONS = 8
# The prompt holds the rows up to this size; the rest is in LIST.
PROMPT_ROWS = 40_000
MAX_FIELD = 300
# The end reminder lists at most this many files of each kind.
MAX_REMINDED = 15
HELPER_FIELDS = (
    "what", "when", "version", "project", "made_by", "replaced", "flag",
    "relevant",
)
FLAGS = ("ok", "replaced", "other project", "draft", "unclear")
RISKY_FLAGS = ("replaced", "other project", "draft")
# Words in a file name that mark a version or a copy, not what it is.
VERSION_WORDS = frozenset(
    "rev revision ver version v r draft final copy old new latest updated"
    " update amended issued issue orig original backup bak tmp superseded"
    " current prelim preliminary".split()
)
# Converted kinds whose text is written to TEXT; a text file is its own text.
CONVERTED = ("PDF", "Word", "Excel", "PowerPoint", "email")

_MONTHS = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?"
    r"|dec(?:ember)?"
)
DATE = re.compile(
    r"(?i)\b(?:(?:19|20)\d\d[-/.](?:0?[1-9]|1[0-2])[-/.]\d{1,2}"
    rf"|\d{{1,2}}[-/. ](?:{_MONTHS})[-/., ]+(?:19|20)\d\d"
    rf"|(?:{_MONTHS})\.? \d{{1,2}},? (?:19|20)\d\d"
    r"|\d{1,2}[/.]\d{1,2}[/.](?:19|20)\d\d)\b"
)
# "Project: X", "Rev. C", "Date = ...", "Prepared by: ..."
_KEYS = (
    r"title|subject|project|job|client|owner|site|contract|rev(?:ision)?"
    r"|version|ver|issue|issued|date|dated|status|draft|prepared(?: by)?"
    r"|author|written by|checked(?: by)?|approved(?: by)?|reviewed(?: by)?"
    r"|ref(?:erence)?|doc(?:ument)?|drawing|dwg|sheet|run|case|from|to|sent"
    r"|cc|file|filename|created|modified|generated|software|program"
)
KEY_LINE = re.compile(
    rf"(?i)^\W{{0,3}}(?:{_KEYS})\b\.?\s*(?:no\.?|number|#|id|name)?\s*[:#=]"
)
STRONG = re.compile(
    r"(?i)\b(?:superseded|supersedes|obsolete|withdrawn|do not use|not for"
    r" construction|preliminary|draft|for information only|replaced by"
    r"|replaces|void|revision\s+\w{1,4}|rev\.?\s*[a-z0-9]{1,3}|issued for"
    r"|version\s+[\w.]{1,8}|job\s*(?:no|number|#)|project\s*(?:no|number|#))\b"
)
TOKEN = re.compile(r"\w[\w.\-]*\w|\w")
WORD = re.compile(r"\w+")


def _shorten(text: str, limit: int = MAX_FIELD) -> str:
  """One line of at most `limit` characters."""
  text = " ".join(str(text).split())
  return text if len(text) <= limit else text[: limit - 3] + "..."


# The scan, without the container: everything a row needs from a file's bytes.


@dataclasses.dataclass
class Row:
  """One file's row in the list."""

  path: str  # as the agent sees it: relative to the workdir when under it
  real: str  # canonical absolute path in the container
  size: int
  kind: str = ""
  units: str = ""  # e.g. "12 pages"
  text_path: str = ""  # its text in TEXT, for converted files
  labels: list[str] = dataclasses.field(default_factory=list)
  note: str = ""  # why it was not read, if it was not
  mentioned_in: list[str] = dataclasses.field(default_factory=list)
  in_instruction: bool = False
  lookalikes: list[tuple[str, str]] = dataclasses.field(default_factory=list)
  series: int = 0  # files named like it, when they are a series
  helper: dict[str, str] = dataclasses.field(default_factory=dict)
  read: bool = False  # its text was read
  sketch: frozenset[int] = frozenset()
  name_key: str = ""

  def flag(self) -> str:
    """The helper's flag, or ''."""
    return self.helper.get("flag", "").strip().lower()

  def risks(self) -> list[str]:
    """Why citing this file needs a second look, or []."""
    out = []
    flag = self.flag()
    if flag in RISKY_FLAGS:
      out.append(f"flagged {flag}")
    replaced = self.helper.get("replaced", "").strip()
    low = replaced.lower()
    if replaced and flag != "replaced" and not low.startswith(
        ("no", "not stated", "unknown", "n/a")
    ):
      out.append(f"replaced: {replaced}")
    if self.lookalikes:
      names = ", ".join(p for p, _ in self.lookalikes)
      out.append(f"look-alikes: {names}")
    return out

  def lines(self) -> list[str]:
    """The row, as Markdown lines."""
    head = [self.kind or "file"]
    if self.units:
      head.append(self.units)
    head.append(deliverables._size(self.size))  # pylint: disable=protected-access
    out = [f"## {self.path}", "- type: " + ", ".join(head)]
    if self.text_path:
      out[-1] += f"; text: {self.text_path}"
    if self.note:
      out.append(f"- not read: {self.note}")
    if self.labels:
      out.append("- labels: " + " | ".join(self.labels))
    elif self.read:
      out.append("- labels: none found at its start or end")
    if self.in_instruction:
      out.append("- named in the instruction")
    if self.mentioned_in:
      shown = self.mentioned_in[:MAX_MENTIONS]
      more = len(self.mentioned_in) - len(shown)
      out.append(
          "- mentioned in: "
          + ", ".join(shown)
          + (f" and {more} more" if more > 0 else "")
      )
    if self.lookalikes:
      out.append(
          "- look-alikes: "
          + ", ".join(f"{p} ({why})" for p, why in self.lookalikes)
      )
    if self.series:
      out.append(f"- one of a series of {self.series} files named like it")
    if self.helper:
      out.append(
          "- "
          + "; ".join(
              f"{k.replace('_', ' ')}: {self.helper[k]}"
              for k in HELPER_FIELDS
              if self.helper.get(k)
          )
      )
    return out


def kind_by_name(name: str) -> str:
  """A file's kind from its extension alone, for files not read."""
  ext = posixpath.splitext(name.lower())[1].lstrip(".")
  if f".{ext}" in documents.IMAGES:
    return f"image ({ext})"
  return f"{ext} file" if ext else "file"


@dataclasses.dataclass
class Extracted:
  """What the scan takes from one file's bytes."""

  kind: str
  units: str = ""
  text: str = ""
  converted: bool = False  # its text differs from its bytes
  note: str = ""


def extract(name: str, data: bytes) -> Extracted:
  """Turns a file's bytes into text, with the harness's own packages.

  Args:
    name: The file's name or path, for its extension.
    data: Its bytes.

  Returns:
    Its kind, its units (pages, sheets...), its text (up to `MAX_TEXT`
    characters), whether that text was converted, and why it has none.
  """
  ext = posixpath.splitext(name.lower())[1]
  if not data:
    return Extracted(kind_by_name(name), note="the file is empty")
  if ext in documents.IMAGES:
    return Extracted(kind_by_name(name), note="an image: view it to read it")
  is_pdf = ext == ".pdf" or data[:5] == b"%PDF-"
  lock = documents.PDFIUM if is_pdf else contextlib.nullcontext()
  with lock:
    try:
      doc = documents.open_document(name, data)
    except documents.Unreadable as exc:
      if data[:2] == b"PK" and "zip archive" in str(exc):
        return _zip_listing(data)
      return Extracted(kind_by_name(name), note=_shorten(str(exc), 200))
    try:
      parts, total = [], 0
      for n in range(1, doc.count + 1):
        label, text = doc.get(n)
        if doc.unit != "part":
          text = f"--- {label} ---\n{text}\n"
        parts.append(text)
        total += len(text)
        if total >= MAX_TEXT:
          break
      text = "".join(parts)[:MAX_TEXT]
    finally:
      if doc.close is not None:
        doc.close()
  if doc.kind == "text file":
    units = f"{len(text.splitlines()):,} lines"
  elif doc.unit == "part":
    units = ""
  else:
    plural = "s" if doc.count != 1 else ""
    units = f"{doc.count} {doc.unit}{plural}"
    if doc.names:
      units += " (" + ", ".join(doc.names[:10]) + (
          ", ..." if len(doc.names) > 10 else ""
      ) + ")"
  converted = doc.kind.startswith(CONVERTED)
  return Extracted(doc.kind, units, text, converted)


def _zip_listing(data: bytes) -> Extracted:
  """A zip archive: the names of the files in it, as its text."""
  try:
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
  except (zipfile.BadZipFile, ValueError) as exc:
    return Extracted("zip archive", note=_shorten(str(exc), 200))
  text = "\n".join(names[:5000])
  return Extracted("zip archive", f"{len(names)} files inside", text, True)


def label_lines(text: str) -> list[str]:
  """The label-like lines at the start and at the end of a file's text.

  Title blocks, cover pages and email headers sit at the start; stamps,
  revision tables, signatures and title blocks of drawings often at the end.

  Args:
    text: The file's text.

  Returns:
    Lines like `start: "Project: ..."` and `end: "Rev C, 2024-03-01"`.
  """
  lines = [
      line.strip()
      for line in text.splitlines()
      if line.strip() and not re.fullmatch(r"--- .* ---|columns: .*", line.strip())
  ]
  if not lines:
    return []
  head = lines[:EDGE_LINES]
  tail = lines[max(EDGE_LINES, len(lines) - EDGE_LINES) :]
  out: list[str] = []
  seen: set[str] = set()

  def add(where: str, line: str) -> None:
    key = line.lower()
    if key not in seen:
      seen.add(key)
      out.append(f'{where}: "{_shorten(line, MAX_LABEL)}"')

  first = re.sub(r"^row \d+: ", "", head[0])
  add("first line", first)
  for where, part, cap in (
      ("start", head[1:], MAX_LABELS_START),
      ("end", tail, MAX_LABELS_END),
  ):
    found = 0
    for line in part:
      if found >= cap:
        break
      if _is_label(line):
        before = len(out)
        add(where, re.sub(r"^row \d+: ", "", line))
        found += len(out) - before
  return out


def _is_label(line: str) -> bool:
  """Whether a line looks like a label: title, project, revision, date..."""
  line = re.sub(r"^row \d+: ", "", line)
  if len(line) > 200:
    return False
  if KEY_LINE.search(line):
    return True
  separators = sum(line.count(c) for c in ",\t|;")
  if separators >= 4:  # a data row, even with a date in it
    return False
  return bool(STRONG.search(line) or DATE.search(line))


def tokens(text: str) -> set[str]:
  """The lower-case name-like words of a text, also without an extension."""
  out = set()
  for token in TOKEN.findall(text.lower()):
    out.add(token)
    if "." in token:
      out.add(token.rsplit(".", 1)[0])
  return out


def name_keys(path: str) -> set[str]:
  """The words a text may name a file by: its name, and its stem if distinct.

  A stem counts when it is long enough not to be a common word: six letters
  or more, with a digit or a separator in it.
  """
  base = posixpath.basename(path).lower()
  keys = {base}
  stem = posixpath.splitext(base)[0]
  if stem != base and len(stem) >= 6 and re.search(r"[\d_\-. ]", stem):
    keys.add(stem)
  return keys


def mentions(text_tokens: set[str], text: str, keys: dict[str, list[int]]) -> set[int]:
  """The rows a text names, by `name_keys`.

  Args:
    text_tokens: `tokens(text)`.
    text: The lower-case text, for names with spaces.
    keys: Each name key, with the rows it names.

  Returns:
    The indexes of the rows named.
  """
  found: set[int] = set()
  for key, rows in keys.items():
    if (" " in key and key in text) or key in text_tokens:
      found.update(rows)
  return found


def name_key(path: str) -> str:
  """A file's name without version words, numbers or its extension.

  `report_revC.pdf` and `report_revD.docx` both give `report`.
  """
  stem = posixpath.splitext(posixpath.basename(path).lower())[0]
  words = re.findall(r"[a-z]+", stem)
  kept = [
      w
      for w in words
      if len(w) > 1
      and w not in VERSION_WORDS
      and not re.fullmatch(r"(?:rev|ver|v|r)[a-z]", w)
  ]
  return " ".join(kept)


def sketch(text: str) -> frozenset[int]:
  """The smallest hashes of a text's word triples, numbers made alike.

  Two sketches estimate how much of their texts two files share
  (`similarity`), without keeping either text.
  """
  words = WORD.findall(re.sub(r"\d+", "0", text[:100_000].lower()))
  shingles = {" ".join(words[i : i + 3]) for i in range(len(words) - 2)}
  if len(shingles) < MIN_SHINGLES:
    return frozenset()
  hashes = {zlib.crc32(s.encode()) for s in shingles}
  return frozenset(heapq.nsmallest(SKETCH, hashes))


def similarity(a: frozenset[int], b: frozenset[int]) -> float:
  """The estimated share of word triples two texts share, 0 to 1."""
  if not a or not b:
    return 0.0
  if len(a & b) < SIMILAR * min(len(a), len(b)) / 2:  # far apart: skip
    return 0.0
  union = heapq.nsmallest(SKETCH, a | b)
  both = sum(1 for h in union if h in a and h in b)
  return both / len(union)


def find_lookalikes(rows: list[Row]) -> None:
  """Fills each row's look-alikes: files named like it, or with like text."""
  found: dict[int, dict[int, str]] = {i: {} for i in range(len(rows))}
  groups: dict[str, list[int]] = {}
  for i, row in enumerate(rows):
    if row.name_key:
      groups.setdefault(row.name_key, []).append(i)
  for members in groups.values():
    if len(members) > SERIES:
      for i in members:
        rows[i].series = len(members)
      continue
    for i in members:
      for j in members:
        if i != j:
          found[i][j] = "similar name"
  sketched = [i for i, row in enumerate(rows) if row.sketch]
  similar: dict[int, list[tuple[float, int]]] = {i: [] for i in sketched}
  for n, i in enumerate(sketched):
    for j in sketched[n + 1 :]:
      score = similarity(rows[i].sketch, rows[j].sketch)
      if score >= SIMILAR:
        similar[i].append((score, j))
        similar[j].append((score, i))
  for i, pairs in similar.items():
    if len(pairs) > SERIES:  # one of many files alike: a series
      rows[i].series = max(rows[i].series, len(pairs) + 1)
      continue
    for score, j in pairs:
      why = f"{score:.0%} of its text alike"
      found[i][j] = f"{found[i][j]}, {why}" if j in found[i] else why
  for i, others in found.items():
    ranked = sorted(others.items(), key=lambda kv: (", " not in kv[1], kv[0]))
    rows[i].lookalikes = [
        (rows[j].path, why) for j, why in ranked[:MAX_LOOKALIKES]
    ]


def find_mentions(rows: list[Row], texts: dict[int, str], instruction: str) -> None:
  """Fills `mentioned_in` and `in_instruction` from the files' texts."""
  keys = key_index(rows)
  for i, text in texts.items():
    low = text.lower()
    for j in mentions(tokens(low), low, keys):
      if j != i and rows[i].path not in rows[j].mentioned_in:
        rows[j].mentioned_in.append(rows[i].path)
  low = instruction.lower()
  for j in mentions(tokens(low), low, keys):
    rows[j].in_instruction = True


def key_index(rows: list[Row]) -> dict[str, list[int]]:
  """Each name key (`name_keys`), with the rows it names."""
  keys: dict[str, list[int]] = {}
  for i, row in enumerate(rows):
    for key in name_keys(row.path):
      keys.setdefault(key, []).append(i)
    # a path as the instruction or a file may give it, e.g. inputs/a.csv
    if "/" in row.path:
      keys.setdefault(row.path.lower(), []).append(i)
  return keys


def render(rows: list[Row], workdir: str, helped: bool) -> str:
  """The list, as one Markdown file."""
  read = sum(r.read for r in rows)
  head = [
      "# The project's files",
      "",
      f"Every file in {workdir} when the work started, one row each"
      f" ({len(rows)} files, {read} read). Built by the harness: the type,"
      " the label-like lines found at each file's start and end, the files"
      " that name it, and look-alikes (files with a similar name or text).",
  ]
  if helped:
    head.append(
        "The line after them was filled in by a helper that read the file:"
        " what it is, when, version, project, who made it, whether it was"
        ' replaced, and a flag. "not stated" means the file does not say;'
        ' "(from the file name)" means only the name says so.'
    )
  head.append(
      "Before you cite a file, check its row. A file flagged replaced, other"
      " project or draft, or with look-alikes, may not be the record you"
      " mean."
  )
  body = []
  for row in rows:
    body += [""] + row.lines()
  return "\n".join(head + body) + "\n"


# The helper's report.


def clean_report(entry: Any) -> dict[str, str]:
  """The helper's fields for one file, cut to size; `{}` if none."""
  if not isinstance(entry, dict):
    return {}
  out = {}
  for key in HELPER_FIELDS:
    value = entry.get(key)
    if value is None or value == "":
      continue
    if isinstance(value, bool):
      value = "yes" if value else "no"
    out[key] = _shorten(str(value))
  if out.get("flag") and out["flag"].lower() not in FLAGS:
    out["flag"] = f"unclear ({out['flag']})"[:MAX_FIELD]
  return out


def risky(rows: list[Row]) -> list[Row]:
  """The rows whose citation needs a second look."""
  return [r for r in rows if r.risks()]


def is_relevant(row: Row, cited: bool) -> bool:
  """Whether a file looks needed: named, cited, or judged so by the helper."""
  said = row.helper.get("relevant", "").strip().lower()
  return row.in_instruction or cited or said.startswith("yes")


def reminder_text(
    citations: list[tuple[str, Row]], unopened: list[Row]
) -> str:
  """The one end reminder: risky citations and relevant files never opened.

  Args:
    citations: `(deliverable, row)` for each risky file a deliverable names.
    unopened: The relevant files the agent never opened.

  Returns:
    The prompt, or "" when there is nothing to say.
  """
  if not citations and not unopened:
    return ""
  text = [
      "[harness check] Before you finish, check these against the file list"
      f" ({LIST}). This is the only such reminder."
  ]
  if citations:
    lines = [
        f"- {where} names {row.path}: {'; '.join(row.risks())}"
        for where, row in citations[:MAX_REMINDED]
    ]
    if len(citations) > MAX_REMINDED:
      lines.append(f"- and {len(citations) - MAX_REMINDED} more")
    text.append(
        "Your deliverables name files whose row warns about them:\n"
        + "\n".join(lines)
        + "\n\nFor each, open the file and its row and make sure it is the"
        " record you mean: the right project, run and revision, and not one"
        " a later file replaced. If it is, leave the citation. If not, cite"
        " the right record, or say plainly what the file is."
    )
  if unopened:
    lines = [f"- {row.path}" for row in unopened[:MAX_REMINDED]]
    if len(unopened) > MAX_REMINDED:
      lines.append(f"- and {len(unopened) - MAX_REMINDED} more")
    text.append(
        "These files look relevant (the instruction or your deliverables name"
        " them, or the file list marks them relevant), but you never opened"
        " them:\n"
        + "\n".join(lines)
        + "\n\nOpen the ones that matter and check your deliverables against"
        " them."
    )
  text.append(gate.FINISH)
  return "\n\n".join(text)


def workspace_holds(work: str, folder: str) -> bool:
  """Whether `folder` is in the workspace `work`, or holds it."""
  work, folder = work.rstrip("/") or "/", folder.rstrip("/") or "/"
  return (
      work == folder
      or folder.startswith(work.rstrip("/") + "/")
      or work.startswith(folder.rstrip("/") + "/")
  )


class Limit:
  """Keeps the helper within its tokens and its time (`Run.watch`).

  When `HELPER_NUDGE_REPLIES` replies have gone by without a report, the
  helper is told once to report from the rows at once. When either cap
  nears, it is told once to report what it has. Past a cap, its run is
  aborted once the tool calls of its last reply have run, so a report made
  in that reply still counts.
  """

  def __init__(self, run: Any, tokens: int, seconds: float, log: Any):
    self.run, self.tokens, self.log = run, tokens, log
    self.started = time.monotonic()
    self.until = self.started + seconds
    self.seconds = seconds
    self.pi: Any = None
    self.warned = self.over = self.aborted = False
    self.why = ""
    self.replies = 0  # replies with tool calls
    self.reported = self.nudged = False

  def spent(self) -> str:
    return (
        f"{self.run.tokens:,} of {self.tokens:,} tokens,"
        f" {time.monotonic() - self.started:.0f} of {self.seconds:.0f} s"
    )

  async def check(self, event: dict[str, Any]) -> None:
    """`Run.watch` for the helper."""
    if self.pi is None:
      return
    if event.get("type") == "turn_end":
      if self.over and not self.aborted:
        self.aborted = True
        self.pi.abort()
        await self.log(f"stopped the helper at its {self.why} limit: {self.spent()}")
      return
    message = event.get("message") or {}
    if message.get("stopReason") != "toolUse":
      return
    self.replies += 1
    if any(
        isinstance(block, dict)
        and block.get("type") == "toolCall"
        and block.get("name") == "report_labels"
        for block in message.get("content") or []
    ):
      self.reported = True
    now = time.monotonic()
    if self.run.tokens >= self.tokens or now >= self.until:
      self.over = True
      self.why = "token" if self.run.tokens >= self.tokens else "time"
    elif not self.warned and (
        self.run.tokens >= HELPER_WARN * self.tokens
        or now >= self.started + HELPER_WARN * self.seconds
    ):
      self.warned = True
      self.pi.steer(
          "[harness] Your budget is nearly used. Report what you have found"
          " now with report_labels, then stop."
      )
      await self.log(f"told the helper to report: {self.spent()}")
    elif (
        not self.reported
        and not self.nudged
        and self.replies >= HELPER_NUDGE_REPLIES
    ):
      self.nudged = True
      self.pi.steer(NUDGE)
      await self.log(
          f"told the helper to report from the rows: no report after"
          f" {self.replies} replies; {self.spent()}"
      )

  def left(self) -> bool:
    """Whether there is budget for another prompt."""
    return (
        not self.over
        and self.run.tokens < HELPER_WARN * self.tokens
        and time.monotonic() < self.started + HELPER_WARN * self.seconds
    )


def helper_note(workdir: str) -> str:
  """The helper's system prompt addition."""
  return (
      "You are labelling the files of an engineering project, so that an"
      " engineer working on a task later cites the right records. You only"
      f" read: the project folder is {workdir}; do not change, create or"
      " delete anything in it. Use /tmp for any scratch work.\n\n"
      "For each file, find out from its own content:\n"
      "- what: what it is, in a few words (e.g. a test report, a mesh log of"
      " one run, a client email);\n"
      "- when: its date;\n"
      "- version: its revision or version;\n"
      "- project: the project, job, site, run or case it belongs to, with its"
      " number;\n"
      "- made_by: who made it (person or company);\n"
      "- replaced: whether a later file or revision replaces it: no, or yes"
      " and by which file;\n"
      "- flag: ok, replaced, other project (it belongs to a project, run or"
      " case other than the one the task is about), draft, or unclear;\n"
      "- relevant: yes, maybe or no, for the task's question.\n\n"
      "Never guess. When the file does not say, answer \"not stated\". When"
      " only the file's name says it, add \"(from the file name)\". Compare"
      " look-alike files with each other: which run, which revision, which"
      " project each belongs to, and which is the later one.\n\n"
      "Your budget allows only a few replies, so work in two passes. First,"
      " before you open any file, report every file from its row alone: its"
      " label lines often say what it is, its date, version and project;"
      " answer \"not stated\" where they do not. Then, with the budget left,"
      " open the files that matter most and report them again with what you"
      " found: a later report of a file updates its row. Report with"
      " report_labels, about twenty files a call; you may make several calls"
      " in one reply. Your replies are not read."
  )


NUDGE = (
    "[harness] You have reported no file yet, and your budget allows only a"
    " few more replies. Report every file now from its row alone, about"
    " twenty files a call, before you open anything else."
)


def helper_prompt(instruction: str, rows: list[Row], listing: str) -> str:
  """The helper's first request."""
  rows_text = listing
  if len(rows_text) > PROMPT_ROWS:
    rows_text = rows_text[:PROMPT_ROWS].rsplit("\n## ", 1)[0] + (
        f"\n\n(The list goes on: read the rest in {LIST}.)"
    )
  return (
      "The task the engineer was given, for context (do not do it):\n\n"
      f"<instruction>\n{instruction}\n</instruction>\n\n"
      f"The harness has listed the project's {len(rows)} files, below and in"
      f" {LIST}. Text versions of the PDF, Office and email files are in"
      f" {TEXT}/<path>.txt; grep them there. First report every file from"
      " its row, without opening it: the files the instruction names, the"
      " files with look-alikes and the files whose labels say draft, replaced"
      " or another project first. Then open the files that matter most and"
      " report them again.\n\n"
      + rows_text
  )


def more_prompt(left: list[Row]) -> str:
  """A request to go on, with the files not yet reported."""
  names = "\n".join(f"- {r.path}" for r in left[:60])
  more = f"\n- and {len(left) - 60} more" if len(left) > 60 else ""
  return (
      f"[harness] {len(left)} files have no report from you yet. Go on with"
      f" them, the most important first, and report with report_labels:\n"
      f"{names}{more}"
  )


# The list, in the task container.


class FileList:
  """Builds the file list, serves the helper's reports, and reminds once."""

  def __init__(self, checks: gate.Gate):
    self.checks = checks
    self.session = checks.session
    self.rows: list[Row] = []
    self.work = ""  # the workdir's canonical path
    self.ready = False  # the list is written in the container
    self.helped = False
    self.opened: set[int] = set()  # rows the agent opened
    self._by_path: dict[str, int] = {}

  async def log(self, text: str, limit: int = 2000) -> None:
    """Logs one `labels:` line to the serve log and the task log."""
    line = f"labels: {text}"[:limit]
    print(line, file=sys.stderr, flush=True)
    await self.session.log(line)

  # Building.

  async def build(
      self, run_for: float | None, stop_at: float | None, helper: Any
  ) -> None:
    """Scans the workspace, writes the list, and has the helper fill it in.

    Never raises but on a cancel: a failure is logged, and the agent works
    without the list (or with the scan's list, if the helper failed).

    Args:
      run_for: Seconds the run has, or `None` without a limit.
      stop_at: `time.monotonic()` value at which the agent is stopped.
      helper: `helper(system_note, stop_at)` returns `(run, pi)`: the helper's
        token count (`harness.Run`) and its Pi, started by `async with`.
    """
    if MODE == "off":
      await self.log("off")
      return
    try:
      await self.scan(run_for)
      if not self.rows:
        return
      await self.write()
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.log(f"no list: the scan failed: {type(exc).__name__}: {exc}")
      self.ready = False
      return
    why = self.no_helper(run_for, stop_at)
    if why:
      await self.log(f"no helper: {why}")
      return
    try:
      await self.label(helper, self.helper_seconds(run_for), stop_at)
      await self.write()
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.log(
          f"the helper failed, so the list has the scan only:"
          f" {type(exc).__name__}: {exc}"
      )

  def no_helper(self, run_for: float | None, stop_at: float | None) -> str:
    """Why the helper does not run, or ''."""
    if MODE == "basic":
      return "LABELS=basic"
    if HELPER_TOKENS <= 0 or HELPER_MAX_SEC <= 0:
      return "no budget"
    if run_for is not None and run_for < HELPER_MIN_RUN_SEC:
      return f"the run is short ({run_for:.0f} s)"
    if not any(r.read for r in self.rows):
      return "no file could be read"
    if stop_at is not None and stop_at - time.monotonic() < HELPER_MIN_RUN_SEC:
      return "no time"
    return ""

  @staticmethod
  def helper_seconds(run_for: float | None) -> float:
    """The helper's time cap."""
    if run_for is None:
      return HELPER_MAX_SEC
    return max(60.0, min(HELPER_MAX_SEC, HELPER_SHARE * run_for))

  async def scan(self, run_for: float | None) -> None:
    """The scan: every file's row, without a model."""
    started = time.monotonic()
    seconds = SCAN_MAX_SEC if run_for is None else min(
        SCAN_MAX_SEC, max(30.0, SCAN_SHARE * run_for)
    )
    deadline = started + seconds
    listing = self.checks.baseline
    if listing is None:
      listing = await self.checks.list_files()
    self.work = (await self.checks.canonical(["."]))["."]
    folder = (await self.checks.canonical([DIR]))[DIR]
    if workspace_holds(self.work, folder):
      raise ValueError(f"{DIR} would be in the workspace {self.work}")
    self.rows = [
        Row(gate._shown(path, self.work), path, _int(size))  # pylint: disable=protected-access
        for path, (size, _) in sorted(listing.items())
    ]
    if not self.rows:
      await self.log("no files in the workspace")
      return
    self._index()
    for row in self.rows:
      row.kind = kind_by_name(row.path)
      row.name_key = name_key(row.path)
    done = await self.session.exec(
        f"rm -rf {shlex.quote(DIR)} && mkdir -p {shlex.quote(TEXT)}",
        timeout_sec=60,
    )
    if done.get("exit_code") != 0:
      raise ValueError(f"could not make {DIR}: {str(done.get('output'))[-200:]}")
    texts: dict[int, str] = {}
    budget = {"files": MAX_READ, "bytes": MAX_BYTES, "written": MAX_TEXT_WRITTEN}
    gate_ = asyncio.Semaphore(READS_AT_ONCE)

    async def one(i: int) -> None:
      async with gate_:
        await self._read_one(i, texts, budget, deadline)

    # the files the instruction names first, then the small ones
    instruction = self.session.instruction.lower()
    keys = key_index(self.rows)
    named = mentions(tokens(instruction), instruction, keys)
    order = sorted(
        range(len(self.rows)),
        key=lambda i: (i not in named, self.rows[i].size),
    )
    await asyncio.gather(*(one(i) for i in order))
    find_mentions(self.rows, texts, self.session.instruction)
    texts.clear()
    find_lookalikes(self.rows)
    read = sum(r.read for r in self.rows)
    labelled = sum(bool(r.labels) for r in self.rows)
    alike = sum(bool(r.lookalikes) for r in self.rows)
    await self.log(
        f"listed: {len(self.rows)} files, {read} read, {labelled} with"
        f" labels, {alike} with look-alikes, in"
        f" {time.monotonic() - started:.1f} s"
    )

  async def _read_one(
      self, i: int, texts: dict[int, str], budget: dict[str, int], deadline: float
  ) -> None:
    """Reads one file, turns it into text and fills its row."""
    row = self.rows[i]
    ext = posixpath.splitext(row.path.lower())[1]
    if ext in documents.IMAGES:
      row.note = "an image: view it to read it"
      return
    if row.size > ONE_READ:
      row.note = "too large for the scan"
      return
    if time.monotonic() >= deadline:
      row.note = "the scan ran out of time"
      return
    if budget["files"] <= 0 or budget["bytes"] < row.size:
      row.note = "the scan read its limit of files"
      return
    budget["files"] -= 1
    budget["bytes"] -= row.size
    result = await self.session.read_result(row.real)
    if not result.get("ok") or result.get("truncated"):
      row.note = _shorten(str(result.get("error") or "it could not be read"), 200)
      return
    data = base64.b64decode(result.get("content_b64") or "")
    left = deadline - time.monotonic()
    try:
      got = await asyncio.wait_for(
          asyncio.to_thread(extract, row.path, data),
          max(1.0, min(CONVERT_TIMEOUT_SEC, left)),
      )
    except asyncio.TimeoutError:
      row.note = "it took too long to turn into text"
      return
    except Exception as exc:  # pylint: disable=broad-exception-caught
      row.note = _shorten(f"{type(exc).__name__}: {exc}", 200)
      return
    del data
    row.kind = got.kind
    row.units = got.units
    row.note = got.note
    if not got.text.strip():
      return
    row.read = True
    row.labels = label_lines(got.text)
    row.sketch = sketch(got.text)
    texts[i] = got.text
    if got.converted and budget["written"] >= len(got.text):
      budget["written"] -= len(got.text)
      target = f"{TEXT}/{row.path.lstrip('/')}.txt"
      try:
        await self.session.write_file(target, got.text)
        row.text_path = target
      except taskbridge.TaskError as exc:
        row.note = _shorten(f"its text could not be saved: {exc}", 200)

  def _index(self) -> None:
    self._by_path = {}
    for i, row in enumerate(self.rows):
      self._by_path[row.path] = i
      self._by_path[row.real] = i

  def find(self, path: str) -> int | None:
    """The row of a path as the agent or the helper gives it, or `None`."""
    path = str(path or "").strip().strip("`'\"").strip()
    if not path:
      return None
    if path.startswith(TEXT + "/") and path.endswith(".txt"):
      path = path[len(TEXT) + 1 : -4]
      if path in self._by_path:
        return self._by_path[path]
      path = "/" + path
    norm = posixpath.normpath(path)
    if norm in self._by_path:
      return self._by_path[norm]
    if self.work and not norm.startswith("/"):
      full = posixpath.normpath(posixpath.join(self.work, norm))
      return self._by_path.get(full)
    workdir = posixpath.normpath(self.session.workdir)
    if norm.startswith(workdir.rstrip("/") + "/"):
      return self._by_path.get(norm[len(workdir.rstrip("/")) + 1 :])
    return None

  async def write(self) -> None:
    """Writes the list to `LIST` in the task container."""
    text = render(self.rows, self.session.workdir, self.helped)
    await self.session.write_file(LIST, text)
    self.ready = True
    await self.log(f"written: {LIST}, {len(text):,} characters")

  # The helper.

  async def label(self, helper: Any, seconds: float, stop_at: float | None) -> None:
    """Has the helper fill in the rows, within its tokens and its time."""
    run, pi_ = None, None
    stop = time.monotonic() + seconds + HELPER_GRACE_SEC
    if stop_at is not None:
      stop = min(stop, stop_at)
    run, pi_ = helper(helper_note(self.session.workdir), stop)
    limit = Limit(run, HELPER_TOKENS, seconds, self.log)
    run.watch = limit.check
    listing = render(self.rows, self.session.workdir, False)
    await self.log(
        f"helper started: cap {HELPER_TOKENS:,} tokens, {seconds:.0f} s"
    )
    outcome = ""
    async with pi_:
      limit.pi = pi_
      prompt = helper_prompt(self.session.instruction, self.rows, listing)
      for n in range(HELPER_PROMPTS):
        before = sum(bool(r.helper) for r in self.rows)
        outcome = await pi_.prompt(prompt)
        left = [r for r in self.rows if r.read and not r.helper]
        after = sum(bool(r.helper) for r in self.rows)
        if (
            outcome != "settled"
            or not left
            or limit.aborted
            or not limit.left()
            or (n > 0 and after == before)
        ):
          break
        prompt = more_prompt(left)
    labelled = sum(bool(r.helper) for r in self.rows)
    self.helped = labelled > 0
    flagged = sum(r.flag() in RISKY_FLAGS for r in self.rows)
    await self.log(
        f"helper ended ({outcome or 'not started'}): {labelled} of"
        f" {len(self.rows)} files labelled, {flagged} flagged; {limit.spent()}"
    )
    with contextlib.suppress(Exception):
      await run.report()

  async def report(self, fields: dict[str, Any]) -> dict[str, Any]:
    """The helper's `report_labels` tool, through the relay."""
    entries = fields.get("files")
    if not isinstance(entries, list):
      return {"ok": False, "error": "files must be a list of {path, ...}"}
    recorded, unknown = 0, []
    for entry in entries[:200]:
      path = entry.get("path") if isinstance(entry, dict) else None
      i = self.find(str(path or ""))
      if i is None:
        unknown.append(_shorten(str(path), 100))
        continue
      found = clean_report(entry)
      if found:
        self.rows[i].helper.update(found)
        recorded += 1
    left = [r.path for r in self.rows if r.read and not r.helper]
    await self.log(
        f"report: {recorded} recorded"
        + (f", {len(unknown)} unknown: {', '.join(unknown[:10])}" if unknown else "")
        + f"; {len(left)} left"
    )
    text = f"Recorded {recorded} file{'s' if recorded != 1 else ''}."
    if unknown:
      text += f" Not in the list: {', '.join(unknown[:10])}."
    text += (
        f" {len(left)} files read by the harness have no report yet"
        + (f", e.g. {', '.join(left[:5])}." if left else ".")
    )
    return {"ok": True, "text": text}

  def routes(self) -> dict[str, Any]:
    """The relay route of the helper's report tool, for `gate.GateRelay`."""
    return {"labels/report": self.report}

  # The agent.

  def agent_note(self) -> str:
    """The note for the agent's system prompt, or "" without a list."""
    if not self.ready:
      return ""
    helper = (
        ", and what a helper found each file to be (date, version, project,"
        " author, whether it was replaced)"
        if self.helped
        else ""
    )
    return (
        f"The harness has listed the project's {len(self.rows)} files in"
        f" {LIST}: each file's type, the title, project, revision, date and"
        " status lines found at its start and end, the files that name it,"
        f" and look-alike files{helper}. Text versions of its PDF, Office and"
        f" email files are in {TEXT}, to search with grep. Before you cite a"
        " file as evidence, read its row: if it is flagged replaced, other"
        " project or draft, or has look-alikes, make sure it is the record"
        " you mean."
    )

  def reviewer_note(self, referee: bool = False) -> str:
    """The same list, for the review's reviewer or referee; "" without a list.

    For `review.reviewer_note` and `review.referee_note` (issue 2): the
    reviewer checks the deliverable's citations against the list, and the
    referee uses it to see which record is current. Both are told to keep out
    of /tmp, so the note says the list is the exception.

    Args:
      referee: Whether the note is for the referee.
    """
    if not self.ready:
      return ""
    helper = (
        ", and what a helper found each file to be (when, which version and"
        " project, whether it was replaced)"
        if self.helped
        else ""
    )
    if referee:
      use = (
          " Use a file's row to see whether a record is current, but open the"
          " record itself before you rule on what it says."
      )
    else:
      use = (
          " Check each record the deliverable cites against its row: a file"
          " replaced by a later one, from another project or run, or confused"
          " with a look-alike is a finding."
      )
    return (
        f"The harness has listed the project's files in {LIST}: each file's"
        " type, label lines (title, project, revision, date, status), the"
        f" files that name it and look-alikes{helper}. Text versions of the"
        f" PDF, Office and email files are in {TEXT}. These are the"
        f" harness's own, not scratch work: you may read anything in {DIR}."
        + use
    )

  def path(self) -> str:
    """The list's path in the task container, or "" without a list."""
    return LIST if self.ready else ""

  def watch(self, on_event: Any) -> Any:
    """Wraps the agent's `Run.on_event` to note the files it opens."""

    async def wrapped(event: dict[str, Any]) -> None:
      with contextlib.suppress(Exception):
        self.see(event)
      await on_event(event)

    return wrapped

  def see(self, event: dict[str, Any]) -> None:
    """Notes the files one of the agent's tool calls opens."""
    if event.get("type") != "tool_execution_start" or not self.rows:
      return
    name, args = event.get("toolName"), event.get("args") or {}
    if not isinstance(args, dict):
      return
    if name == "bash":
      command = str(args.get("command") or "").lower()
      for i, row in enumerate(self.rows):
        if i not in self.opened and posixpath.basename(row.path).lower() in command:
          self.opened.add(i)
      return
    path = args.get("path")
    if path:
      i = self.find(str(path))
      if i is not None:
        self.opened.add(i)

  async def remind(
      self,
      pi: Any,
      stop_at: float | None,
      after: Callable[[], Any],
      min_sec: float,
  ) -> bool:
    """Sends the one end reminder, if there is anything to say.

    Runs after the gate has passed. Never blocks the run: when there is no
    time, or it fails, it is logged and skipped.

    Args:
      pi: The agent's Pi, which has settled.
      stop_at: `time.monotonic()` value at which Pi is stopped, or `None`.
      after: Runs the gate again after the agent's turn; returns whether
        every deliverable passes.
      min_sec: The time a round needs to be worth starting.

    Returns:
      Whether every deliverable passes: True when nothing was sent.
    """
    if not self.ready:
      return True
    try:
      citations, unopened = await self.end_check()
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.log(f"end check failed: {type(exc).__name__}: {exc}")
      return True
    message = reminder_text(citations, unopened)
    what = (
        f"{len(citations)} risky citation{'s' if len(citations) != 1 else ''}"
        + (f" ({', '.join(f'{w} names {r.path}' for w, r in citations[:10])})" if citations else "")
        + f", {len(unopened)} relevant file{'s' if len(unopened) != 1 else ''}"
        " never opened"
        + (f" ({', '.join(r.path for r in unopened[:10])})" if unopened else "")
    )
    if not message:
      await self.log(f"end check: nothing to remind ({what})")
      return True
    left = math.inf if stop_at is None else stop_at - time.monotonic()
    if left < min_sec:
      await self.log(f"end check: no time to remind ({left:.0f} s left): {what}")
      return True
    await self.log(f"sent back: {what}")
    outcome = await pi.prompt(message)
    if outcome != "settled":
      await self.log(f"the agent did not finish the reminder ({outcome})")
      return False
    return await after()

  async def end_check(self) -> tuple[list[tuple[str, Row]], list[Row]]:
    """The deliverables' risky citations, and relevant files never opened."""
    keys = key_index(self.rows)
    cited: set[int] = set()
    citations: list[tuple[str, Row]] = []
    for item in self.checks.items:
      data, _ = await self.checks.fetch(item.path)
      if not data:
        continue
      got = await asyncio.to_thread(extract, item.path, data)
      low = got.text.lower()
      own = self.find(item.path)
      for i in sorted(mentions(tokens(low), low, keys)):
        if i == own:
          continue
        cited.add(i)
        if self.rows[i].risks():
          citations.append((item.path, self.rows[i]))
    own = {self.find(d.path) for d in self.checks.items}
    unopened = [
        row
        for i, row in enumerate(self.rows)
        if i not in self.opened
        and i not in own
        and row.read
        and is_relevant(row, i in cited)
    ]
    return citations, unopened


def _int(value: Any) -> int:
  """A size from the listing, or 0."""
  try:
    return int(float(value))
  except (TypeError, ValueError):
    return 0

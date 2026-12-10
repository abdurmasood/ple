"""The review: a conversation that did not write the deliverable checks it.

When the deliverable gate (`gate.py`) passes, the harness
(`harness.run_review`) has the work checked before the run ends. One reviewer
has two checklists (`checklist`): the memo checklist when every declared
deliverable is a document, and the design checklist for anything else, such
as a design or calculation package.

1. Check. A reviewer, a fresh conversation with the same model, gets the
   instruction, the finished files and read access to the project folder,
   and nothing of the first conversation's working.
   - Memo: it first judges the file from its own text, against questions a
     senior engineer would ask, and reports. Then it opens the records the
     main claims rest on, and reports its full list.
   - Design: it first writes its own rule list from the instruction and the
     files the task provides, without opening the package. Then it makes
     three passes, reporting its full list after each. Rule list: is every
     rule group in the package, and met? Sums: do the reported numbers match
     its own re-check of the design, one case first? A gap over the task's
     tolerance, or over `MISMATCH` where it gives none, is a finding. Format:
     does each file hold what the instruction asks for? When budget is left,
     it re-checks more cases.
   A finding without evidence is dropped.
2. Correct. The author, the first conversation, fixes each finding or rejects
   it with a reason.
3. Back-check. The same reviewer marks each of its own findings dealt with or
   still open. It raises nothing new.
4. Tie-breaker. A referee, a third fresh conversation, rules on the findings
   the author rejected and the reviewer still holds open. Its rulings are
   final.
5. Last correction. The author fixes what is still open and agreed, and what
   the referee upheld.

On a design, the author is told to pass every hard check before it saves
cost, to keep `MARGIN` room on each hard limit, and, where a rule reads two
ways, to meet both or the stricter one and say so. The referee rules the
same way, and re-runs a disputed number itself.

Before each correction the harness keeps the files as they stand, which pass
the gate (`keep`). If a correction leaves them failing it, it puts that
version back (`restore`).

This module holds what the review knows: the findings, and what each side
said about them, which reach it through the relay from `review-tools.ts`
(reviewer and referee) and `task-tools.ts` (author). It also holds the
prompts, and the guard that undoes any change the reviewer's or the referee's
commands make to the workspace. Nothing here knows any task.

To measure the review, `save_before` can write the work as it stands when the
review starts to the serve log, for `tools/before_after.py` to grade.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import io
import json
import math
import posixpath
import re
import shlex
import sys
from typing import Any
import zipfile

import deliverables
import gate
import taskbridge

# The most findings sent to the author, the most important first.
MAX_FINDINGS = 10
# Limits on a report: characters per field, evidence per finding.
MAX_FIELD = 2000
MAX_EVIDENCE = 8
# Characters of a document's text shown in a prompt, each and in all.
MAX_DOC = 100_000
MAX_DOCS = 200_000
# Files the memo checklist reads: documents, by extension. Any other
# deliverable gets the design checklist.
DOCUMENTS = (
    "docx",
    "docm",
    "odt",
    "pdf",
    "md",
    "markdown",
    "txt",
    "text",
    "rst",
    "html",
    "htm",
)

# The two checklists, as `Review.kind`.
MEMO, DESIGN = "memo", "design"
# On a design: the room to leave on each hard limit, and the gap between a
# reported number and the reviewer's own that is a mismatch when the task
# gives no tolerance.
MARGIN = 0.05
MISMATCH = 0.01

# The review's steps, as `Review.phase`.
CHECK, CORRECT, BACK_CHECK, REFEREE, LAST = (
    "check",
    "correct",
    "back-check",
    "referee",
    "last",
)
# What each side can say about a finding.
FIXED, REJECTED = "fixed", "rejected"
DEALT, OPEN = "dealt with", "open"
UPHELD, DISMISSED = "upheld", "dismissed"
# Free-form words mapped to those, by how the normalized text starts.
_ANSWERS = {
    "fix": FIXED,
    "accept": FIXED,
    "agree": FIXED,
    "done": FIXED,
    "part": FIXED,
    "reject": REJECTED,
    "disagree": REJECTED,
    "decline": REJECTED,
    "dispute": REJECTED,
}
_STATUSES = {
    "dealt": DEALT,
    "resolved": DEALT,
    "closed": DEALT,
    "fixed": DEALT,
    "done": DEALT,
    "ok": DEALT,
    "open": OPEN,
    "still open": OPEN,
    "not": OPEN,
    "unresolved": OPEN,
}
_RULINGS = {
    "uphold": UPHELD,
    "upheld": UPHELD,
    "reviewer": UPHELD,
    "dismiss": DISMISSED,
    "author": DISMISSED,
}


@dataclasses.dataclass
class Evidence:
  """A record a finding rests on, and what it says."""

  source: str  # a path in the project folder, or "instruction"
  says: str


@dataclasses.dataclass
class Finding:
  """One finding, and what each side said about it."""

  id: str
  kind: str  # the pass that found it: coverage or claims
  where: str
  problem: str
  evidence: list[Evidence]
  fix: str = ""
  answer: str = ""  # the author's: FIXED, REJECTED, or "" for none
  note: str = ""  # what the author changed, or why it rejects the finding
  status: str = ""  # the back-check's: DEALT, OPEN, or "" for none
  reason: str = ""  # why, from the back-check
  ruling: str = ""  # the referee's: UPHELD, DISMISSED, or "" for none
  ruled: str = ""  # why, from the referee
  change: str = ""  # what the referee says the file must say

  def report(self) -> dict[str, Any]:
    """The reviewer's own words, for the log."""
    return {
        "id": self.id,
        "pass": self.kind,
        "where": self.where,
        "problem": self.problem,
        "evidence": [dataclasses.asdict(e) for e in self.evidence],
        "fix": self.fix,
    }

  def text(self) -> str:
    """The finding as the author reads it."""
    head = f"{self.id} ({self.kind})" if self.kind else self.id
    lines = [head, f"Where: {self.where}", f"Problem: {self.problem}"]
    lines.append("Evidence:")
    lines += [f"- {e.source}: {e.says}" for e in self.evidence]
    if self.fix:
      lines.append(f"Suggested fix: {self.fix}")
    return "\n".join(lines)


def _field(value: Any, limit: int = MAX_FIELD) -> str:
  """A report's text field, on one line and cut to `limit` characters."""
  if value is None or isinstance(value, (dict, list)):
    return ""
  text = " ".join(str(value).split())
  return text if len(text) <= limit else text[: limit - 3] + "..."


def _word(value: Any, words: dict[str, str]) -> str:
  """Maps a free-form status such as `Dealt_with` to one of `words`' values."""
  text = " ".join(str(value or "").lower().replace("_", " ").split())
  text = text.replace("-", " ")
  return next((w for key, w in words.items() if text.startswith(key)), "")


def parse_findings(raw: Any) -> tuple[list[Finding], list[str]]:
  """Validates the reviewer's findings, dropping those without evidence.

  Args:
    raw: The `findings` argument of `report_findings`.

  Returns:
    `(kept, dropped)`: the findings with evidence, without ids yet, and a
    reason for each one dropped.

  Raises:
    ValueError: With a message for the reviewer, if `raw` is not a list.
  """
  if not isinstance(raw, list):
    raise ValueError(
        "findings must be a list of {pass, where, problem, evidence, fix}"
    )
  kept, dropped = [], []
  for n, entry in enumerate(raw, 1):
    if not isinstance(entry, dict):
      dropped.append(f"finding {n}: not an object")
      continue
    problem = _field(entry.get("problem"))
    evidence = []
    items = entry.get("evidence")
    for item in items if isinstance(items, list) else []:
      if isinstance(item, dict):
        source, says = _field(item.get("source"), 500), _field(item.get("says"))
        if source and says:
          evidence.append(Evidence(source, says))
    if not problem:
      dropped.append(f"finding {n}: it does not say what is wrong")
    elif not evidence:
      dropped.append(
          f"finding {n} ({_field(problem, 80)}): no evidence, i.e. no record"
          " and what it says"
      )
    else:
      kept.append(
          Finding(
              id="",
              kind=_field(entry.get("pass"), 40).lower(),
              where=_field(entry.get("where")) or "(not given)",
              problem=problem,
              evidence=evidence[:MAX_EVIDENCE],
              fix=_field(entry.get("fix")),
          )
      )
  return kept, dropped


def parse_marks(
    raw: Any, ids: list[str], status_key: str, words: dict[str, str]
) -> tuple[dict[str, tuple[str, str, dict[str, Any]]], list[str]]:
  """Validates a list of `{id, <status_key>, ...}` marks on the findings.

  Args:
    raw: The list from the tool call.
    ids: The findings' ids.
    status_key: The field holding the status, e.g. `answer`.
    words: Free-form words mapped to the statuses (`_word`).

  Returns:
    `({id: (status, note, entry)}, problems)`, where `note` is the entry's
    `note`, `reason` or `change` field and `problems` says what was skipped.

  Raises:
    ValueError: With a message for the model, if `raw` is not a list.
  """
  if not isinstance(raw, list):
    raise ValueError(f"give a list of {{id, {status_key}, ...}}")
  marks, problems = {}, []
  for n, entry in enumerate(raw, 1):
    if not isinstance(entry, dict):
      problems.append(f"entry {n} is not an object")
      continue
    number = re.search(r"\d+", _field(entry.get("id"), 40))
    fid = f"R{int(number.group())}" if number else ""
    status = _word(entry.get(status_key), words)
    if fid not in ids:
      problems.append(
          f"entry {n}: {fid or 'no id'} is not one of {', '.join(ids)}"
      )
    elif not status:
      problems.append(
          f"{fid}: {status_key} {entry.get(status_key)!r} is not one of"
          f" {', '.join(sorted(set(words.values())))}"
      )
    else:
      note = _field(entry.get("note") or entry.get("reason"))
      marks[fid] = (status, note, entry)
  return marks, problems


def is_document(path: str) -> bool:
  """Whether the review reads a deliverable at `path`: a document."""
  ext = posixpath.splitext(path)[1].lstrip(".").lower()
  return ext in DOCUMENTS


def applies(items: list[gate.Deliverable]) -> str:
  """Returns why the memo checklist does not apply to `items`, or ''."""
  if not items:
    return "no declared deliverables"
  others = [i.path for i in items if not is_document(i.path)]
  if others:
    return f"not every deliverable is a document: {', '.join(others[:5])}"
  return ""


def checklist(items: list[gate.Deliverable]) -> tuple[str, str]:
  """Picks the checklist for `items`.

  Args:
    items: The declared deliverables.

  Returns:
    `(kind, skip)`: `MEMO` when every deliverable is a document, `DESIGN`
    when any is not; or `("", why)` when the review does not apply.
  """
  if not items:
    return "", "no declared deliverables"
  return (MEMO if not applies(items) else DESIGN), ""


def package_texts(path: str, data: bytes) -> list[tuple[str, str]]:
  """The text of each file inside an archive, for the reviewer's prompts.

  Args:
    path: The archive's path, which names each file inside it.
    data: The archive's bytes.

  Returns:
    `[("<path> > <name>", text)]`, or a note for a file it does not read;
    `[]` when `data` is not an archive.
  """
  try:
    zf = zipfile.ZipFile(io.BytesIO(data))
    infos = [i for i in zf.infolist() if not i.is_dir()]
  except (zipfile.BadZipFile, ValueError, OSError, EOFError):
    return []
  out = []
  for info in infos:
    name = f"{path} > {info.filename}"
    kind, _ = deliverables.kind_of("", info.filename)
    if info.file_size > deliverables.MAX_MEMBER_BYTES:
      text = "(too large to read here: extract it and open it yourself)"
    elif kind in ("file", "zip", "png", "jpeg"):
      text = "(not read here: extract it and open it yourself)"
    else:
      try:
        text = deliverables.text_of(info.filename, "", zf.read(info))
      except deliverables.Unreadable as exc:
        text = f"(the harness could not read its text: {exc})"
      except (zipfile.BadZipFile, ValueError, OSError, EOFError) as exc:
        text = f"(the harness could not read it: {exc})"
    out.append((name, text))
  return out


async def documents(checks: gate.Gate) -> list[tuple[str, str]]:
  """Reads each declared deliverable's text, for the reviewer's prompts.

  Args:
    checks: The gate, holding the declared deliverables.

  Returns:
    `[(path, text)]`, with each text cut to `MAX_DOC` and all to `MAX_DOCS`
    characters, or a note when the text cannot be read. An archive is
    followed by each file inside it (`package_texts`).
  """
  found = []
  for item in checks.items:
    try:
      data, error = await checks.fetch(item.path)
    except taskbridge.TaskError as exc:
      data, error = None, str(exc)
    if data is None:
      text = f"(the harness could not read it: {error or 'there is no file'})"
    else:
      try:
        text = await asyncio.to_thread(
            deliverables.text_of, item.path, item.type, data
        )
      except deliverables.Unreadable as exc:
        text = f"(the harness could not read its text: {exc})"
    found.append((item.path, text))
    kind, _ = deliverables.kind_of(item.type, item.path)
    if data is not None and kind == "zip":
      found += await asyncio.to_thread(package_texts, item.path, data)
  out, total = [], 0
  for path, text in found:
    room = max(0, min(MAX_DOC, MAX_DOCS - total))
    if len(text) > room:
      text = (
          text[:room]
          + f"\n[... cut at {room:,} characters: read the rest from the file]"
      )
    total += len(text)
    out.append((path, text))
  return out


class Review:
  """What the review knows: the findings, and what each side said about them.

  The conversations' report tools reach it through the relay (`routes`). The
  loop in `harness.run_review` sets `phase`, which decides which reports are
  taken.
  """

  def __init__(self, session: taskbridge.Session, kind: str = MEMO):
    self.session = session
    self.kind = kind  # the checklist: MEMO or DESIGN
    self.phase = ""
    self.findings: list[Finding] = []
    self.reported = False  # whether the reviewer has reported its findings
    self.answered = False  # whether the author has answered them
    self.backchecked = False
    self.ruled = False
    # the files before a correction, which passed the gate (`keep`)
    self.good: Version | None = None

  async def log(self, text: str, limit: int = 2000) -> None:
    """Logs one review line to the serve log and the task log."""
    line = f"review: {text}"[:limit]
    print(line, file=sys.stderr, flush=True)
    await self.session.log(line)

  def routes(self) -> dict[str, Any]:
    """The relay routes of the report tools, for `gate.GateRelay`."""
    return {
        "review/findings": self.report_findings,
        "review/answers": self.answer_findings,
        "review/backcheck": self.report_backcheck,
        "review/rulings": self.rule,
    }

  def ids(self) -> list[str]:
    return [f.id for f in self.findings]

  def find(self, fid: str) -> Finding:
    return next(f for f in self.findings if f.id == fid)

  def still_open(self, rejected: bool) -> list[Finding]:
    """The findings the back-check left open, rejected by the author or not."""
    return [
        f
        for f in self.findings
        if f.status == OPEN and (f.answer == REJECTED) == rejected
    ]

  # The reports, through the relay.

  async def report_findings(self, fields: dict[str, Any]) -> dict[str, Any]:
    """Takes the reviewer's findings; a second report replaces the first."""
    if self.phase != CHECK:
      return {
          "ok": False,
          "error": (
              "The findings are closed: raise nothing new. Report on your"
              " findings with report_backcheck when the request asks for it."
          ),
      }
    try:
      found, dropped = parse_findings(fields.get("findings"))
    except ValueError as exc:
      return {"ok": False, "error": str(exc)}
    if len(found) > MAX_FINDINGS:
      dropped += [
          f"{_field(f.problem, 80)}: over the limit of {MAX_FINDINGS}"
          for f in found[MAX_FINDINGS:]
      ]
      found = found[:MAX_FINDINGS]
    for n, finding in enumerate(found, 1):
      finding.id = f"R{n}"
    self.findings, self.reported = found, True
    listed = json.dumps([f.report() for f in found])
    await self.log(
        f"findings: {len(found)} kept, {len(dropped)} dropped: {listed}",
        limit=20000,
    )
    if dropped:
      await self.log(f"dropped: {'; '.join(dropped)}", limit=5000)
    text = [
        f"Recorded {len(found)} finding{'s' if len(found) != 1 else ''}"
        + (f": {', '.join(self.ids())}." if found else ".")
    ]
    if dropped:
      text.append("Dropped: " + "; ".join(dropped) + ".")
    text.append("Calling report_findings again replaces this list.")
    return {"ok": True, "text": " ".join(text)}

  async def answer_findings(self, fields: dict[str, Any]) -> dict[str, Any]:
    """Takes the author's answers (`answer_findings`)."""
    if self.phase not in (CORRECT, LAST) or not self.findings:
      return {
          "ok": False,
          "error": "There are no review findings to answer now.",
      }
    try:
      marks, problems = parse_marks(
          fields.get("answers"), self.ids(), "answer", _ANSWERS
      )
    except ValueError as exc:
      return {"ok": False, "error": str(exc)}
    for fid, (answer, note, _) in marks.items():
      finding = self.find(fid)
      finding.answer, finding.note = answer, note
    self.answered = True
    listed = json.dumps(
        [{"id": i, "answer": a, "note": n} for i, (a, n, _) in marks.items()]
    )
    await self.log(f"answers: {listed}", limit=10000)
    return _marked(marks, problems, self.ids())

  async def report_backcheck(self, fields: dict[str, Any]) -> dict[str, Any]:
    """Takes the reviewer's back-check (`report_backcheck`)."""
    if self.phase != BACK_CHECK:
      return {
          "ok": False,
          "error": "Report the back-check only when the request asks for it.",
      }
    try:
      marks, problems = parse_marks(
          fields.get("results"), self.ids(), "status", _STATUSES
      )
    except ValueError as exc:
      return {"ok": False, "error": str(exc)}
    for fid, (status, reason, _) in marks.items():
      finding = self.find(fid)
      finding.status, finding.reason = status, reason
    self.backchecked = True
    listed = json.dumps(
        [{"id": i, "status": s, "reason": r} for i, (s, r, _) in marks.items()]
    )
    await self.log(f"back-check: {listed}", limit=10000)
    return _marked(marks, problems, self.ids())

  async def rule(self, fields: dict[str, Any]) -> dict[str, Any]:
    """Takes the referee's rulings (`rule`)."""
    disputed = [f.id for f in self.still_open(rejected=True)]
    if self.phase != REFEREE:
      return {"ok": False, "error": "There is nothing to rule on now."}
    try:
      marks, problems = parse_marks(
          fields.get("rulings"), disputed, "ruling", _RULINGS
      )
    except ValueError as exc:
      return {"ok": False, "error": str(exc)}
    for fid, (ruling, reason, entry) in marks.items():
      finding = self.find(fid)
      finding.ruling, finding.ruled = ruling, reason
      finding.change = _field(entry.get("change"))
    self.ruled = True
    listed = json.dumps([
        {"id": i, "ruling": r, "reason": n, "change": e.get("change") or ""}
        for i, (r, n, e) in marks.items()
    ])
    await self.log(f"rulings: {listed}", limit=10000)
    return _marked(marks, problems, disputed)


def _marked(
    marks: dict[str, Any], problems: list[str], ids: list[str]
) -> dict[str, Any]:
  """The tool result for a list of marks: what was recorded, what was not."""
  text = [f"Recorded {len(marks)} of {len(ids)}."]
  missing = [i for i in ids if i not in marks]
  if missing:
    text.append(f"Not recorded: {', '.join(missing)}.")
  if problems:
    text.append("Skipped: " + "; ".join(problems) + ".")
  if missing or problems:
    text.append("Call again with every one to replace this list.")
  return {"ok": True, "text": " ".join(text)}


class Guard:
  """Undoes what the reviewer's and the referee's commands change.

  They have no tools that write, but a command can. Before each of their
  turns the guard lists the workspace and keeps a copy of each declared
  deliverable. After it, it puts back each deliverable that changed, deletes
  the files that are new, and reports any other file that changed, which it
  cannot put back.
  """

  def __init__(self, checks: gate.Gate):
    self.checks = checks
    self.files: dict[str, tuple[str, str]] | None = None
    self.copies: dict[str, bytes | None] = {}  # None: there was no file

  async def before(self) -> None:
    """Lists the workspace and copies the deliverables."""
    try:
      self.files = await self.checks.list_files()
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      self.files = None  # the deliverables are still guarded
    self.copies = {}
    for item in self.checks.items:
      data, error = await self.checks.fetch(item.path)
      if data is not None or not error:
        self.copies[item.path] = data

  async def after(self) -> str:
    """Undoes the changes since `before`.

    Returns:
      What was undone, and what could not be, or '' when nothing changed.
    """
    done, gone_copies = [], []
    session = self.checks.session
    for path, data in self.copies.items():
      now, _ = await self.checks.fetch(path)
      if now == data:
        continue
      if data is None:
        gone_copies.append(path)
      else:
        await session.write_file(path, data)
        done.append(f"put back {path}")
    if gone_copies:
      await _remove(session, gone_copies)
      done.append(f"deleted {', '.join(gone_copies)}")
    if self.files is None:
      return "; ".join(done)
    now_files = await self.checks.list_files()
    declared = set(
        (await self.checks.canonical(list(self.copies))).values()
    )
    new = sorted(p for p in now_files if p not in self.files)
    new = [p for p in new if p not in declared]
    changed = sorted(
        p
        for p, stamp in now_files.items()
        if p in self.files and self.files[p] != stamp and p not in declared
    )
    gone = sorted(
        p for p in self.files if p not in now_files and p not in declared
    )
    if new:
      await _remove(session, new)
      done.append(f"deleted {len(new)} new: {', '.join(new[:20])}")
    if changed or gone:
      lost = [f"changed {p}" for p in changed] + [f"deleted {p}" for p in gone]
      done.append(f"could not undo: {', '.join(lost[:20])}")
    return "; ".join(done)


async def _remove(session: taskbridge.Session, paths: list[str]) -> None:
  """Deletes files in the task container."""
  quoted = " ".join(shlex.quote(p) for p in paths)
  await session.exec(f"rm -f -- {quoted}", timeout_sec=60)


@dataclasses.dataclass
class Version:
  """The deliverables as they stood when they last passed the gate."""

  items: list[gate.Deliverable]  # the declaration then
  files: dict[str, bytes | None]  # None: there was no file
  message: str  # the final message then
  unsaved: list[str]  # files too large or unreadable to keep


async def keep(checks: gate.Gate) -> Version:
  """Keeps a copy of the declared deliverables and the final message."""
  files, unsaved = {}, []
  for item in checks.items:
    data, error = await checks.fetch(item.path)
    if data is not None or not error:
      files[item.path] = data
    else:
      unsaved.append(item.path)
  return Version(
      list(checks.items), files, checks.session.final_message or "", unsaved
  )


async def restore(checks: gate.Gate, version: Version) -> str:
  """Puts back `version`: its declaration, its files and its final message.

  Args:
    checks: The gate, whose declaration is replaced.
    version: What `keep` copied.

  Returns:
    What was put back, for the log.
  """
  done, gone = [], []
  session = checks.session
  for path, data in version.files.items():
    now, _ = await checks.fetch(path)
    if now == data:
      continue
    if data is None:
      gone.append(path)
    else:
      await session.write_file(path, data)
      done.append(path)
  if gone:
    await _remove(session, gone)
  checks.items = list(version.items)
  session.final_message = version.message or session.final_message
  text = f"put back {', '.join(done) or 'no file'}"
  if gone:
    text += f"; deleted {', '.join(gone)}"
  if version.unsaved:
    text += f"; could not keep {', '.join(version.unsaved)}"
  return text + ", the declaration and the final message"


# The copy of the work as it stands when the review starts. With
# SAVE_BEFORE_REVIEW=on (harness.py), the harness writes it to the serve log,
# so that tools/before_after.py can grade the work before the review as well as
# after it. Only the serve log gets it, of which the kit keeps 4 MiB: at most
# `BEFORE_BYTES` of files, `BEFORE_FILES` files, as base64 in lines of
# `BEFORE_LINE` characters.
BEFORE = "before-review: "
BEFORE_BYTES = 2 << 20
BEFORE_FILES = 200
BEFORE_LINE = 6000


async def save_before(checks: gate.Gate) -> str:
  """Writes the files and the final message, as they stand, to the serve log.

  Copies each declared deliverable, whether a memo or a design package, then
  each other file made or changed in the workspace since the gate's first
  listing, and the final message so far. Writes a
  `start` line; for each file a `file` line with its path, size and SHA-256,
  then its content in `part` lines; the same for the final message; and an
  `end` line. A file that cannot be read, or that the copy has no room for,
  gets a `file` line that says why and no parts.

  Args:
    checks: The gate, holding its first listing and the declared deliverables.

  Returns:
    What was copied, for the review's log.
  """
  sizes: dict[str, int] = {}
  note = ""
  if checks.baseline is None:
    note = "; no first listing, so only the declared files"
  else:
    try:
      now = await checks.list_files()
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      note = f"; no listing ({type(exc).__name__}), so only the declared files"
    else:
      sizes = {
          path: int(stamp[0])
          for path, stamp in now.items()
          if checks.baseline.get(path) != stamp
      }
  # the declared deliverables first, so that they get the room: a design
  # package can leave many other files beside them
  declared = await checks.canonical([i.path for i in checks.items])
  paths = list(dict.fromkeys(declared.values()))
  paths += [p for p in sorted(sizes) if p not in paths]
  work = (await checks.canonical(["."]))["."]
  _say("start", {"workdir": checks.workdir, "canonical": work})
  copied = total = 0
  for n, path in enumerate(paths[:BEFORE_FILES], 1):
    head = {"n": n, "path": path}
    size = sizes.get(path)
    if size is not None and total + size > BEFORE_BYTES:
      _say("file", {**head, "bytes": size, "skipped": "no room"})
      continue
    data, why = await checks.fetch(path)
    if data is None:
      _say("file", {**head, "skipped": why or "no file"})
    elif total + len(data) > BEFORE_BYTES:
      _say("file", {**head, "bytes": len(data), "skipped": "no room"})
    else:
      _say_parts("file", head, data)
      copied, total = copied + 1, total + len(data)
  message = (checks.session.final_message or "").encode("utf-8")
  _say_parts("message", {"n": 0}, message)
  unlisted = max(0, len(paths) - BEFORE_FILES)
  _say("end", {"files": len(paths), "copied": copied, "unlisted": unlisted})
  return (
      f"{copied} of {len(paths)} file{'s' if len(paths) != 1 else ''},"
      f" {total:,} bytes, and the final message ({len(message):,} bytes){note}"
  )


def _say(kind: str, fields: dict[str, Any]) -> None:
  """Writes one line of the copy to the serve log."""
  print(f"{BEFORE}{kind} {json.dumps(fields)}", file=sys.stderr, flush=True)


def _say_parts(kind: str, head: dict[str, Any], data: bytes) -> None:
  """Writes a `file` or `message` line, then `data` in base64 `part` lines."""
  text = base64.b64encode(data).decode("ascii")
  count = math.ceil(len(text) / BEFORE_LINE)
  _say(
      kind,
      {
          **head,
          "bytes": len(data),
          "sha256": hashlib.sha256(data).hexdigest(),
          "parts": count,
      },
  )
  for i in range(count):
    chunk = text[i * BEFORE_LINE : (i + 1) * BEFORE_LINE]
    print(
        f"{BEFORE}part {head['n']} {i + 1}/{count} {chunk}",
        file=sys.stderr,
        flush=True,
    )


# The prompts. Each is general: nothing here names a task.

_SANDBOX = (
    "Your tools act on the task's Linux container, whose working directory is"
    " {workdir}; it has no internet access. You may read any file there and"
    " run commands that read, search or convert files. Change nothing: do not"
    " create, edit, move or delete any file in the workspace, and put any"
    " scratch files in {scratch}. Other files in /tmp are scratch work, not"
    " records: do not open them."
)


# For a task with apps (MCP servers), whose records the review cannot open:
# issue 2 leaves them out, so a claim resting on one is not held against the
# file.
_APPS = {
    "reviewer": (
        " The task also has apps, such as a tracker or a wiki, whose records"
        " you cannot open. A claim that may rest on an app record is a finding"
        " only when a record you can open contradicts it."
    ),
    "referee": (
        " The task also has apps, such as a tracker or a wiki, whose records"
        " you cannot open. Where the author's reason rests on an app record,"
        " rule against it only when a record you can open contradicts it."
    ),
}


# On a design, the reviewer and the referee may run their own calculations.
_CALCULATE = (
    " You may run calculations: write your scripts and their output in"
    " {scratch} and run them there, for example with python3, never in the"
    " workspace. To read the files inside an archive, extract it into"
    " {scratch}. Besides read and bash you may have read_document (PDF,"
    " Office), view (a page or an image) and inspect_cad (DXF, IFC, FreeCAD),"
    " which change nothing."
)
_MISMATCH = (
    "A mismatch is a gap larger than the tolerance the task gives for that"
    f" check, or larger than {MISMATCH:.0%} of the value where it gives none."
)


def reviewer_note(
    workdir: str,
    scratch: str,
    apps: bool = False,
    design: bool = False,
    files: str = "",
) -> str:
  """The reviewer's system prompt addition.

  Args:
    workdir: The task's working directory.
    scratch: The reviewer's scratch folder, outside it.
    apps: Whether the task has apps.
    design: Whether it checks a design (`DESIGN`), not a memo.
    files: Where the harness's file list is and how to use it
      (`labels.FileList.reviewer_note`, issue 3), or "".

  Returns:
    The text.
  """
  if design:
    head = (
        "You are a reviewer. Another engineer, the author, was given an"
        " engineering task and has finished the design or calculation package"
        " it asks for. You check that package as an independent checker: you"
        " see the instruction, the package and the project folder, and nothing"
        " of the author's working. You write your own list of the rules the"
        " design must meet and do your own sums, then compare them with the"
        " package.\n\n"
    )
  else:
    head = (
        "You are a reviewer. Another engineer, the author, was given an"
        " engineering task and has finished the file it asks for. You check"
        " that file against the task's instruction and the project's records,"
        " as an independent checker: you see the instruction, the file and the"
        " project folder, and nothing of the author's working.\n\n"
    )
  return (
      head
      + _SANDBOX.format(workdir=workdir, scratch=scratch)
      + (_CALCULATE.format(scratch=scratch) if design else "")
      + (_APPS["reviewer"] if apps else "")
      + (f"\n\n{files}" if files else "")
      + "\n\nYou report through the tools each request names. The author"
      " reads only what you report there, not your replies."
  )


def referee_note(
    workdir: str,
    scratch: str,
    apps: bool = False,
    design: bool = False,
    files: str = "",
) -> str:
  """The referee's system prompt addition; see `reviewer_note`."""
  numbers = ""
  if design:
    numbers = (
        "- A dispute about a number: re-run the calculation yourself, from the"
        " inputs and the rules, not from either side's working. "
        + _MISMATCH
        + " A hard limit comes before cost: a design that breaks one must"
        " change, whatever it costs.\n"
    )
  return (
      "You are a referee. A reviewer checked an engineering deliverable, and"
      " the deliverable's author rejected some of the reviewer's findings. You"
      " rule on those disputes, and your rulings are final.\n\n"
      + _SANDBOX.format(workdir=workdir, scratch=scratch)
      + (_CALCULATE.format(scratch=scratch) if design else "")
      + (_APPS["referee"] if apps else "")
      + (f"\n\n{files}" if files else "")
      + "\n\nRule by these rules:\n"
      "- A dispute about a fact or a claim: the records decide. The side that"
      " can point to a record that says it wins. If neither can, the file must"
      " say only what the records show.\n"
      "- A dispute about how to read the instruction: the work should satisfy"
      " both readings where it can. Where it cannot, take the stricter"
      " reading, and the file must say so where it lists its assumptions.\n"
      + numbers
      + "Open the records yourself: do not take either side's word for what a"
      " record says.\n\n"
      "You report through the rule tool. Your replies are not read."
  )


def _documents(docs: list[tuple[str, str]]) -> str:
  """The deliverables' text, for a prompt."""
  paths = ", ".join(p for p, _ in docs)
  head = (
      f"The deliverable{'s' if len(docs) != 1 else ''}: {paths}. The text"
      " below is as the harness reads it: open the file itself if you need"
      " its layout, tables or figures."
  )
  blocks = [
      f'<deliverable path="{path}">\n{text}\n</deliverable>'
      for path, text in docs
  ]
  return "\n\n".join([head] + blocks)


def _instruction(text: str) -> str:
  """The instruction, for a prompt."""
  return (
      "The instruction the author was given:\n"
      f"<instruction>\n{text}\n</instruction>"
  )


def check_prompt(instruction: str, docs: list[tuple[str, str]]) -> str:
  """The reviewer's first request: judge the file from its own text.

  The costly mistakes are judgment calls: a conclusion stronger than its
  evidence, an item closed too soon, a scope too narrow. They show in the
  file's own text, so the reviewer judges them, and reports, before it opens
  any record: with records first, it spent its budget reading and reported
  nothing.
  """
  return "\n\n".join([
      "[review] Check the finished deliverable below against the"
      " instruction. This is step 1 of 2: judge it from the instruction and"
      " its own text. Do not open any file in this step.",
      _instruction(instruction),
      _documents(docs),
      "Read it as a skeptical senior engineer who must put their name to it."
      " Ask:\n"
      "1. Does it answer every request in the instruction, for each reader it"
      " addresses? A reader's main question left unanswered, or answered only"
      " by implication, is a finding.\n"
      "2. How strong is each conclusion, against the evidence the file itself"
      " gives? A conclusion stronger than its evidence (verified, proves,"
      " validates, establishes, accurate, complies, safe) is a finding. So is"
      " a file that never says what remains unknown.\n"
      "3. Does it close, approve or mark done anything its own evidence"
      " leaves open, such as a checklist item, an action or an approval? That"
      " is a finding.\n"
      "4. Does each limit, restriction, correction or recommendation cover"
      " everything it should, such as work already done as well as work to"
      " come, and every affected case? Does it cover only what the evidence"
      " points to? A scope too narrow or too wide is a finding.\n"
      "5. Does it say what its findings mean for the decisions that follow,"
      " including the direction of any error: does it leave results safer or"
      " less safe?\n"
      "6. Does it say what has not happened yet, such as a decision, approval"
      " or determination still pending, what must happen next, and which"
      " dates or commitments depend on it?\n"
      "7. Where the argument needs a record, does it say plainly when that"
      " record does not exist, rather than leaning on another one?\n"
      "8. Does it take a decision that belongs to someone else, or leave out"
      " who must take it?\n"
      "9. Does each explanation of a cause follow from the data it cites, and"
      " rule out the other causes?",
      "Report only what would change a reader's conclusion or leaves a"
      " request unanswered, not style or wording. Call report_findings with"
      f" every finding from this step, the most important first, at most"
      f" {MAX_FINDINGS}. For each give where in the file (quote the sentence"
      " or figure; for a missing answer, where it belongs), what is wrong,"
      " the evidence (here the file itself or the instruction, quoted), and"
      " what the file should say instead. Report an empty list if the file"
      " holds up. Then stop: step 2 checks the records.",
  ])


def records_prompt() -> str:
  """The reviewer's second request: check the records the file rests on."""
  return "\n\n".join([
      "[review] Step 2 of 2: check the records. Open the records the file's"
      " main conclusions rest on, the most important first. Check that each"
      " says what the file claims, and that it belongs to what it is cited"
      " for: the same project, run, revision and date. A claim its records do"
      " not support, a figure that does not match its record, and a record"
      " cited for something it does not cover are findings. Open only the"
      " records the claims rest on, not the whole folder, and stop once the"
      " claims that matter are checked.",
      "Then call report_findings once more with your full list: the step 1"
      " findings that still hold and any new ones, the most important first,"
      f" at most {MAX_FINDINGS}. Evidence is a record's path in the project"
      ' folder, or "instruction", or the file itself, and what it says,'
      " quoted where you can, with its page or section. A finding without"
      " evidence is dropped. This list replaces the first. Then stop.",
  ])


# The design checklist's steps (`DESIGN_STEPS`): the rule list first, from the
# instruction alone; then a pass each on the rules, the sums and the format,
# each ending in a full report; then more cases while budget is left.
DESIGN_STEPS = 4


def own_rules_prompt(
    instruction: str, paths: list[str], share: float = 0.25
) -> str:
  """The reviewer's first request on a design: its own rule list.

  It writes the list before it sees the package, so that the list is its own
  and not the author's.

  Args:
    instruction: The task's instruction.
    paths: The package's files.
    share: The share of the check's tokens this step may use
      (`harness.OWN_RULES_SHARE`).
  """
  return "\n\n".join([
      "[review] Check the finished design package against the instruction."
      f" This is step 1 of {DESIGN_STEPS}: your own rule list. Do not open the"
      " package's files in this step: the list must be yours, not the"
      " author's.",
      _instruction(instruction),
      f"The package: {', '.join(paths)}.",
      "Read the instruction and the files that set the rules: the standards,"
      " codes, specifications and templates the task provides. This step may"
      f" use only {share:.0%} of your budget for the check, as checking the"
      " package needs the rest: open input data, schedules and drawings only"
      " where a rule's value is in them. From what you read, and not from the"
      " package, write a numbered list of every rule group the design must"
      " meet."
      " For each rule give: what it limits and its value, with units; whether"
      " it is hard (safety, feasibility, a must or shall) or soft (cost, a"
      " preference); the tolerance the task gives for checking it, if any; and"
      " where it comes from (the file and its section). List the deliverables"
      " too: each file the instruction asks for, its name and format, and what"
      " it must hold. Where a rule can be read two ways, list both readings.",
      "Save the list in your scratch folder and end your turn with how many"
      " rules it has. Report nothing yet.",
  ])


def rules_prompt(docs: list[tuple[str, str]]) -> str:
  """The reviewer's second request on a design: compare the rule lists."""
  return "\n\n".join([
      f"[review] Step 2 of {DESIGN_STEPS}: the rule list. Here is the"
      " package.",
      _documents(docs),
      "Compare your rule list with the package: with its own list of rules,"
      " constraints or checks, if it has one, and with what the design does."
      " Each of these is a finding (pass: rules): a rule group of yours that"
      " the package never states or checks; a hard rule the design breaks; a"
      " rule met only by a reading the instruction does not support. Where a"
      " rule reads two ways, the design should meet both readings, or the"
      " stricter one and say so.",
      "Call report_findings with every finding so far, the most important"
      " first: hard rules the design breaks, then missing rule groups, then"
      f" the rest, at most {MAX_FINDINGS}. For each give where (the file and"
      " its sheet, section or row), what is wrong, the evidence (the file the"
      " rule comes from, or instruction, and what it says, quoted; and what"
      " the package says), and the fix. Report an empty list if the package"
      " holds up. Then stop: step 3 checks the sums.",
  ])


def sums_prompt() -> str:
  """The reviewer's third request on a design: its own sums, one case."""
  return "\n\n".join([
      f"[review] Step 3 of {DESIGN_STEPS}: the sums. Re-check the design with"
      " your own calculation, from the task's inputs and your rule list, not"
      " from the package's working: write your own script in your scratch"
      " folder and run it. Start with one case: the one most likely to govern,"
      " closest to a hard limit.",
      "Compare each number the package reports for that case with yours. "
      + _MISMATCH
      + " A mismatch is a finding (pass: sums): give both numbers and how you"
      " got yours. A hard limit your number breaks is a finding too, even"
      " where the package's number meets it. So is a hard limit met with less"
      f" than {MARGIN:.0%} room to spare: say how close it is.",
      "Then call report_findings again with your full list: the step 2"
      " findings that still hold and the new ones, the most important first,"
      f" at most {MAX_FINDINGS}. This list replaces the last one. Then stop:"
      " step 4 checks the format.",
  ])


def format_prompt() -> str:
  """The reviewer's fourth request on a design: what each file holds."""
  return "\n\n".join([
      f"[review] Step {DESIGN_STEPS} of {DESIGN_STEPS}: the format. Check each"
      " file the instruction asks for: that it is at the path and in the"
      " format asked for, and holds what the instruction asks of it, such as"
      " the sheets, columns, units, sections, drawing layers or calculation"
      " layout it names. Open the files themselves. A file missing, in the"
      " wrong format, or lacking a part the instruction asks for is a finding"
      " (pass: format).",
      "Then call report_findings once more with your full list, the most"
      f" important first, at most {MAX_FINDINGS}. This list replaces the last"
      " one. Then stop.",
  ])


def more_cases_prompt() -> str:
  """The reviewer's request, while budget is left: more cases."""
  return "\n\n".join([
      "[review] There is budget left: re-check more cases with your own"
      " calculation, as in step 3, the next most likely to govern first."
      " Stop once the cases that could break a hard limit are checked.",
      "Then call report_findings once more with your full list, the most"
      f" important first, at most {MAX_FINDINGS}. This list replaces the last"
      " one. Then stop.",
  ])


# What the author is told when it corrects a design.
DESIGN_FIX = (
    "Hard checks come before cost. First make the design meet every hard"
    " rule, even where that costs more; save cost only where no hard rule"
    f" breaks. Keep each value at least {MARGIN:.0%} inside each hard limit."
    " Where a rule can be read two ways, meet both readings, or the stricter"
    " one and say so where the package lists its assumptions. After the"
    " changes, re-run your own check of the whole design and make every number"
    " the package reports match it. If a deliverable is an archive, rebuild it"
    " with the changed files."
)


# Each of the author's steps re-sends its whole conversation, which is long by
# then, so a correction is cheap only in few steps.
FEW_STEPS = (
    "Use as few steps as you can: make all the changes in one go, then check"
    " the changed text once. Look at page images only if you changed the"
    " layout."
)


def correction_prompt(findings: list[Finding], design: bool = False) -> str:
  """The author's request to fix or reject each finding.

  On a design (`design`) it also gets `DESIGN_FIX`.
  """
  n = len(findings)
  return "\n\n".join(
      [
          "[review] An independent reviewer checked your deliverable against"
          " the instruction and the project's records. It saw only the"
          " instruction, your file and the project folder, not your working."
          f" It reports {n} finding{'s' if n != 1 else ''}:"
      ]
      + [f.text() for f in findings]
      + [
          "Open the evidence for each finding yourself. Then fix the file, or"
          " reject the finding with a reason grounded in the records or the"
          " instruction. The reviewer can be wrong: do not weaken a statement"
          " the records support. Keep each file at its path and in its"
          " format.",
      ]
      + ([DESIGN_FIX] if design else [])
      + [
          FEW_STEPS,
          "Then call answer_findings once, with an answer for every finding:"
          " fixed or rejected, and a short note on what you changed or why"
          " you reject it. The reviewer checks your answers, and the harness"
          " checks your files again.",
          gate.FINISH,
      ]
  )


def backcheck_prompt(
    findings: list[Finding], docs: list[tuple[str, str]], design: bool = False
) -> str:
  """The reviewer's request after the correction: its own findings, again."""
  lines = []
  for f in findings:
    if f.answer:
      said = f"The author: {f.answer}. {f.note}".strip()
    else:
      said = "The author did not answer it."
    lines.append(f"{f.id}: {f.problem}\nWhere: {f.where}\n{said}")
  return "\n\n".join(
      ["[review] The author has answered your findings and may have changed"
       " the file."]
      + lines
      + [
          _documents(docs),
          "Look only at your own findings and the changes made for them. For"
          " each finding decide:\n"
          "- dealt with: the file now handles it, or the author's reason for"
          " rejecting it holds up against the records and the instruction;\n"
          "- open: it is not fixed, or the reason for rejecting it does not"
          " hold up. Say why, with the record.\n"
          + (
              "For a finding on a number, re-run your own calculation of that"
              " case against the changed package. "
              + _MISMATCH
              + "\n"
              if design
              else ""
          )
          + "Raise nothing new. Call report_backcheck once, with a status for"
          " every finding. Then stop.",
      ]
  )


def referee_prompt(
    instruction: str, disputes: list[Finding], paths: list[str]
) -> str:
  """The referee's request: the disputed findings and both sides."""
  blocks = []
  for f in disputes:
    evidence = "\n".join(f"- {e.source}: {e.says}" for e in f.evidence)
    blocks.append(
        f"{f.id}\nWhere in the file: {f.where}\n"
        f"The reviewer's finding: {f.problem}\nIts evidence:\n{evidence}\n"
        f"The author rejected it: {f.note or '(no reason given)'}\n"
        "The reviewer, after the author's answer:"
        f" {f.reason or '(no reason given)'}"
    )
  n = len(disputes)
  return "\n\n".join(
      [
          f"[dispute] Rule on {n} disputed finding{'s' if n != 1 else ''}"
          f" about {', '.join(paths)}. Open the file and the records as you"
          " need.",
          _instruction(instruction),
      ]
      + blocks
      + [
          "For each finding rule upheld (the file must change: say exactly"
          " what it must say) or dismissed (the file stands), with your"
          " reason. Call rule once, with a ruling for every finding. Then"
          " stop."
      ]
  )


def last_prompt(
    agreed: list[Finding], upheld: list[Finding], design: bool = False
) -> str:
  """The author's last request: what is still open, and the rulings."""
  parts = [
      "[review] Last round of the review. Nothing reviews it afterwards"
      " apart from the harness's file checks."
  ]
  if agreed:
    parts.append(
        "These findings are still open after the reviewer's back-check:\n\n"
        + "\n\n".join(
            f"{f.id}: {f.problem}\nWhere: {f.where}\n"
            f"Why it is still open: {f.reason or '(no reason given)'}"
            for f in agreed
        )
    )
  if upheld:
    parts.append(
        "A referee ruled on findings you rejected. These rulings are final:\n\n"
        + "\n\n".join(
            f"{f.id}: {f.problem}\nWhere: {f.where}\n"
            f"Ruling: upheld. {f.change} {f.ruled}".rstrip()
            for f in upheld
        )
    )
  parts += [
      "Fix each one in the file now. Keep each file at its path and in its"
      " format.",
      *([DESIGN_FIX] if design else []),
      FEW_STEPS,
      gate.FINISH,
  ]
  return "\n\n".join(parts)


# What the reviewer is told near the end of its own rule list's share of the
# check (`harness.OWN_RULES_SHARE`).
OWN_RULES_NOTE = (
    "[harness] This step's share of your budget is nearly spent. Stop opening"
    " files: write your rule list now from what you have read, save it in"
    " your scratch folder, and end your turn. You can open more files in the"
    " next steps."
)


def budget_note(tool: str) -> str:
  """The message steering a reviewer or referee to report before its cap."""
  return (
      "[harness] The review's budget is nearly spent. Call"
      f" {tool} now with your full list so far, then stop."
  )

"""The deliverable gate: what the agent must deliver, and whether it opens.

The agent declares its deliverables with the `declare_deliverables` tool
(`task-tools.ts`), which reaches `Gate.declare` through `GateRelay`. The harness
checks them when the agent stops (`harness.py`) and sends it back with the
failures; the agent's tools can also ask for a check (`Gate.early_check`). Files
are read from the task container and checked here, in the serve container, by
`deliverables.py`.

The gate also lists the workspace's files before the agent starts, so that at
the end it can name the files the agent made or changed that are not
deliverables (`Gate.leftovers`).

Nothing here knows any task: the declared list comes from the agent alone.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import itertools
import json
import math
import posixpath
import shlex
import sys
import time
from typing import Any

import deliverables
import taskbridge

# Limits on a declaration.
MAX_DELIVERABLES = 100
MAX_PARTS = 100
MAX_PATH = 1000
MAX_PART = 300
# A file larger than one read (10 MB) is copied in parts of this size, up to
# MAX_FETCH in all; a larger file only has to exist.
PART_BYTES = 8_000_000
MAX_FETCH = 200_000_000
# Paths shown in a message about leftover files.
MAX_LISTED = 40
# Directories never listed: hidden ones (apps keep their state in them, e.g.
# `.apps_data`, and so do tools: `.git`, `.venv`) and caches. None of them holds
# an answer, and a reminder must never point the agent at an app's files.
SKIP_DIRS = (".*", "__pycache__", "node_modules")

PASS, FAIL, MISSING = "PASS", "FAIL", "MISSING"
TOO_LARGE = "too large to check"


@dataclasses.dataclass
class Deliverable:
  """One file the agent declared."""

  path: str  # as declared, normalized; relative paths are under the workdir
  type: str  # as declared, e.g. "docx" or "Word memo"
  parts: list[str]  # strings the file must hold


@dataclasses.dataclass
class Checked:
  """A deliverable and the outcome of its check."""

  item: Deliverable
  status: str  # PASS, FAIL or MISSING
  problems: list[str]
  summary: str = ""
  warnings: list[str] = dataclasses.field(default_factory=list)

  def line(self) -> str:
    if self.status == PASS:
      text = f"{PASS} {self.item.path}: {self.summary}"
    else:
      text = f"{self.status} {self.item.path}: {'; '.join(self.problems)}"
    return "\n".join([text] + [f"  note: {w}" for w in self.warnings])


def parse(raw: Any) -> list[Deliverable]:
  """Validates a declaration from the agent.

  Args:
    raw: The tool's `deliverables` argument: a list of objects with `path`,
      `type` and optional `parts`.

  Returns:
    The deliverables, with paths normalized and duplicates merged.

  Raises:
    ValueError: With a message for the agent, if the declaration is invalid.
  """
  if not isinstance(raw, list):
    raise ValueError("deliverables must be a list of {path, type, parts}")
  if len(raw) > MAX_DELIVERABLES:
    raise ValueError(f"declare at most {MAX_DELIVERABLES} files")
  out: dict[str, Deliverable] = {}
  for n, entry in enumerate(raw, 1):
    if not isinstance(entry, dict):
      raise ValueError(f"entry {n} is not an object with a path")
    path = str(entry.get("path") or "").strip().strip("`'\"").strip()
    if not path:
      raise ValueError(f"entry {n} has no path")
    if len(path) > MAX_PATH or "\x00" in path:
      raise ValueError(f"entry {n}: the path is not usable")
    if any(c in path for c in "*?[]"):
      raise ValueError(f"{path}: give the exact path, not a pattern")
    if path.endswith("/"):
      raise ValueError(
          f"{path}: declare each file in a folder, not the folder itself"
      )
    norm = posixpath.normpath(path)
    if norm in (".", "/"):
      raise ValueError(f"{path}: declare files, not the workspace itself")
    kind = str(entry.get("type") or "").strip()[:100]
    parts = entry.get("parts") or []
    if not isinstance(parts, list):
      raise ValueError(f"{path}: parts must be a list of strings")
    parts = [str(p).strip()[:MAX_PART] for p in parts if str(p).strip()]
    if len(parts) > MAX_PARTS:
      raise ValueError(f"{path}: list at most {MAX_PARTS} parts")
    if norm in out:
      merged = out[norm].parts + [p for p in parts if p not in out[norm].parts]
      out[norm] = Deliverable(norm, out[norm].type or kind, merged)
    else:
      out[norm] = Deliverable(norm, kind, parts)
  return list(out.values())


class Gate:
  """Holds the agent's declared deliverables and checks them."""

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.workdir = session.workdir
    self.declared = False  # whether the agent has declared at all
    self.items: list[Deliverable] = []
    self.declarations = 0
    self.baseline: dict[str, tuple[str, str]] | None = None
    # leftover files the agent has been reminded of, so a later check (after
    # a review's correction) reminds it only of new ones
    self.reminded: set[str] = set()
    self._ids = itertools.count(1)

  async def log(self, text: str, limit: int = 2000) -> None:
    """Logs one gate line to the serve log and the task log."""
    line = f"gate: {text}"[:limit]
    print(line, file=sys.stderr, flush=True)
    await self.session.log(line)

  # The agent's side, through GateRelay.

  async def declare(self, raw: Any) -> dict[str, Any]:
    """Records a declaration and returns the check of each declared file.

    Args:
      raw: The tool's `deliverables` argument.

    Returns:
      `{"ok": True, "text": ...}` for the agent, or `{"ok": False, "error":
      ...}` when the declaration is invalid.
    """
    try:
      items = parse(raw)
    except ValueError as exc:
      await self.log(f"declaration refused: {exc}")
      return {"ok": False, "error": str(exc)}
    self.declared, self.items = True, items
    self.declarations += 1
    # JSON, so that tools/compare_deliverables.py can read it back
    listed = json.dumps([dataclasses.asdict(i) for i in items])
    await self.log(f"declaration {self.declarations}: {listed}", limit=15000)
    if not items:
      return {
          "ok": True,
          "text": (
              "Declared no files: the harness will not check any. If the"
              " instruction asks for a file, declare it."
          ),
      }
    try:
      results = await self.check()
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.log(f"declaration check failed: {type(exc).__name__}: {exc}")
      return {
          "ok": True,
          "text": (
              f"Declared {len(items)} files. The harness could not check them"
              " now; it checks them again when you stop."
          ),
      }
    lines = [r.line() for r in results]
    head = (
        f"Declared {len(items)} deliverable{'s' if len(items) != 1 else ''}."
        " Each is checked again when you stop: it must exist, not be empty,"
        " open as its type and hold its parts."
    )
    return {
        "ok": True,
        "text": "\n".join([head, ""] + lines),
        "count": len(results),
        "passing": sum(r.status == PASS for r in results),
    }

  async def early_check(self, reason: str) -> dict[str, Any]:
    """Checks the declared files for the agent's reminder (`task-tools.ts`).

    Args:
      reason: Why the check was asked for, for the log.

    Returns:
      `{"ok": True, "declared": bool, "count": n, "passing": k, "text": ...}`.
    """
    results = await self.check() if self.items else []
    passing = sum(r.status == PASS for r in results)
    await self.log(
        f"early check ({reason[:200]}): {passing} of {len(results)} pass"
        + ("" if self.declared else "; nothing declared yet")
    )
    return {
        "ok": True,
        "declared": self.declared,
        "count": len(results),
        "passing": passing,
        "text": "\n".join(r.line() for r in results),
    }

  # Checks.

  async def check(self) -> list[Checked]:
    """Checks every declared file, one at a time."""
    return [await self.check_one(item) for item in self.items]

  async def check_one(self, item: Deliverable) -> Checked:
    """Reads one declared file from the task container and checks it."""
    try:
      data, error = await self.fetch(item.path)
    except taskbridge.TaskError as exc:
      return Checked(item, FAIL, [f"the harness could not read it: {exc}"])
    if data is None and not error:
      return Checked(item, MISSING, ["there is no file at this path"])
    if data is None and error.startswith(TOO_LARGE):
      return Checked(item, PASS, [], error)
    if data is None:
      return Checked(item, FAIL, [error])
    result = await asyncio.to_thread(
        deliverables.check, item.path, item.type, data, item.parts
    )
    return Checked(
        item,
        PASS if result.ok else FAIL,
        result.problems,
        result.summary,
        result.warnings,
    )

  async def fetch(self, path: str) -> tuple[bytes | None, str]:
    """Reads a file from the task container, in parts when it is over 10 MB.

    Args:
      path: Absolute, or relative to the workdir.

    Returns:
      `(data, "")` when read; `(None, "")` when there is no file there;
      `(None, reason)` when it cannot be read as a file, where a reason that
      starts with `TOO_LARGE` means it exists but is too large to check.
    """
    result = await self.session.read_result(path)
    if not result.get("ok"):
      error = str(result.get("error") or "")
      if "no such file" in error.lower():
        return None, ""
      if "is a directory" in error.lower():
        return None, "it is a folder, not a file"
      return None, f"it cannot be read: {error[:300]}"
    if not result.get("truncated"):
      return base64.b64decode(result.get("content_b64") or ""), ""
    size = int(result.get("size") or 0)
    if size > MAX_FETCH:
      return (
          None,
          f"{TOO_LARGE} ({size:,} bytes), so only its presence is checked",
      )
    return await self._fetch_parts(path, size)

  async def _fetch_parts(
      self, path: str, size: int
  ) -> tuple[bytes | None, str]:
    """Copies a large file into parts in the container's /tmp and reads them."""
    tmp = f"/tmp/.harness-gate-{next(self._ids)}-{int(time.time())}"
    count = max(1, math.ceil(size / PART_BYTES))
    names = [
        "".join(s)
        for s in itertools.islice(
            itertools.product("abcdefghijklmnopqrstuvwxyz", repeat=4), count
        )
    ]
    # It exists (the read found it): if it cannot be copied in parts, its
    # presence is all that is checked.
    too_large = (
        f"{TOO_LARGE} in parts ({size:,} bytes), so only its presence is"
        " checked"
    )
    try:
      done = await self.session.exec(
          f"mkdir -p {tmp} && split -a 4 -b {PART_BYTES} --"
          f" {shlex.quote(path)} {tmp}/p",
          timeout_sec=300,
      )
      if done.get("exit_code") != 0:
        return None, too_large
      chunks = []
      for name in names:
        chunks.append(await self.session.read_file(f"{tmp}/p{name}"))
      return b"".join(chunks), ""
    except taskbridge.TaskError:
      return None, too_large
    finally:
      await self.session.exec(f"rm -rf {tmp}", timeout_sec=60)

  # Leftover files.

  async def take_baseline(self) -> None:
    """Lists the workspace's files before the agent starts."""
    started = time.monotonic()
    try:
      self.baseline = await self.list_files()
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self.baseline = None
      await self.log(f"no workspace list, so no leftover check: {exc}")
      return
    await self.log(
        f"workspace listed: {len(self.baseline)} files in"
        f" {time.monotonic() - started:.1f} s"
    )

  async def list_files(self) -> dict[str, tuple[str, str]]:
    """Lists the files in the workspace and in folders linked from its top.

    Returns:
      `{canonical absolute path: (size, modification time)}`.

    Raises:
      TaskError: If the request fails.
      ValueError: If the container cannot list its files this way.
    """
    if posixpath.normpath(self.workdir) == "/":
      raise ValueError("the workdir is /, too wide to list")
    script = listing_script(self.workdir)
    done = await self.session.exec(script, timeout_sec=120)
    output = str(done.get("output") or "").strip()
    if done.get("exit_code") != 0 or not output.startswith("/tmp/"):
      raise ValueError(f"the listing failed: {output[-300:]}")
    listing = output.splitlines()[-1]
    try:
      result = await self.session.read_result(listing)
    finally:
      await self.session.exec(f"rm -f {shlex.quote(listing)}", timeout_sec=60)
    if not result.get("ok") or result.get("truncated"):
      raise ValueError("the listing could not be read in one piece")
    fields = base64.b64decode(result.get("content_b64") or "").split(b"\0")
    files = {}
    for i in range(0, len(fields) - 2, 3):
      path = fields[i].decode("utf-8", "replace")
      files[path] = (fields[i + 1].decode(), fields[i + 2].decode())
    return files

  async def canonical(self, paths: list[str]) -> dict[str, str]:
    """Maps declared paths to canonical absolute paths in the container."""
    if not paths:
      return {}
    quoted = " ".join(shlex.quote(p) for p in paths)
    done = await self.session.exec(
        f"cd -- {shlex.quote(self.workdir)} && realpath -m -- {quoted}",
        timeout_sec=60,
    )
    lines = str(done.get("output") or "").splitlines()
    if done.get("exit_code") == 0 and len(lines) == len(paths):
      return dict(zip(paths, lines))
    return {
        p: posixpath.normpath(posixpath.join(self.workdir, p)) for p in paths
    }

  async def leftovers(self) -> tuple[list[str], list[str]] | None:
    """Names the files made or changed since the baseline that are not declared.

    Returns:
      `(new, changed)` as paths shown to the agent (relative to the workdir
      where they are under it), or `None` when there is no baseline.
    """
    if self.baseline is None:
      return None
    now = await self.list_files()
    declared = set(
        (await self.canonical([i.path for i in self.items])).values()
    )
    work = (await self.canonical(["."]))["."]
    new, changed = [], []
    for path, stamp in sorted(now.items()):
      if path in declared:
        continue
      if path not in self.baseline:
        new.append(_shown(path, work))
      elif self.baseline[path] != stamp:
        changed.append(_shown(path, work))
    return new, changed


def listing_script(workdir: str) -> str:
  """The bash script that lists the workspace's files into a file in /tmp.

  Lists `workdir` and the folders that links at its top point to, skipping
  `SKIP_DIRS`, as NUL-separated path, size and modification time, then prints
  the listing's path. Needs GNU find.

  Args:
    workdir: The task's working directory.

  Returns:
    The script.
  """
  prune = " -o ".join(f"-name {shlex.quote(d)}" for d in SKIP_DIRS)
  # -mindepth 1: a root is never pruned, even when its own name is hidden
  script = f"""
find / -maxdepth 0 -printf '' 2>/dev/null || {{ echo 'no GNU find'; exit 5; }}
work=$(cd -- {shlex.quote(workdir)} && pwd -P) || exit 3
roots=("$work")
shopt -s nullglob dotglob
for link in "$work"/*; do
  [ -L "$link" ] && [ -d "$link" ] || continue
  target=$(cd -- "$link" && pwd -P) || continue
  [ "$target" = / ] && continue
  case "$target/" in "$work"/*) continue ;; esac
  case "$work/" in "$target"/*) continue ;; esac
  roots+=("$target")
done
out=$(mktemp /tmp/.harness-files.XXXXXX) || exit 4
find "${{roots[@]}}" -mindepth 1 \\( -type d \\( {prune} \\) \\) -prune \\
  -o -type f -printf '%p\\0%s\\0%T@\\0' > "$out" 2>/dev/null
echo "$out"
"""
  return script


def _shown(path: str, work: str) -> str:
  """Shows `path` relative to the workdir `work` when it is under it."""
  prefix = work.rstrip("/") + "/"
  return path[len(prefix) :] if path.startswith(prefix) else path


def _listed(paths: list[str]) -> str:
  """Lists paths one per line, cut at `MAX_LISTED`."""
  lines = [f"  {p}" for p in paths[:MAX_LISTED]]
  if len(paths) > MAX_LISTED:
    lines.append(f"  ... and {len(paths) - MAX_LISTED} more")
  return "\n".join(lines)


FINISH = (
    "Then finish with your full final summary of what you delivered and where:"
    " your last reply is what the graders read."
)


def undeclared_prompt() -> str:
  """The message sending back an agent that never declared its deliverables."""
  return (
      "[harness check] You have not declared your deliverables, so the harness"
      " cannot check them. Call declare_deliverables now with every file the"
      " instruction asks you to deliver. Its result shows whether each file"
      " passes. Fix any failure. "
      + FINISH
  )


def failure_prompt(results: list[Checked], round_no: int, rounds: int) -> str:
  """The message sending the agent back with the files that fail."""
  failing = [r for r in results if r.status != PASS]
  lines = "\n".join(r.line() for r in failing)
  return (
      f"[harness check {round_no} of {rounds}] Your run is not finished:"
      f" {len(failing)} of {len(results)} declared deliverables fail the"
      f" harness's checks.\n\n{lines}\n\nFix each one now: write or repair the"
      " file at exactly that path, so that it opens as its type and holds its"
      " parts. If your declaration is wrong (a path, type or part the"
      " instruction does not ask for), call declare_deliverables again with the"
      " corrected list. The harness checks again when you stop. "
      + FINISH
  )


def leftover_prompt(new: list[str], changed: list[str]) -> str:
  """The one reminder about files that are not deliverables."""
  text = ["[harness check] Every declared deliverable passes."]
  if new:
    text.append(
        "These files are new in the workspace since you started, but are not"
        f" declared deliverables:\n{_listed(new)}\n\nGraders read every file"
        " you create or change in the workspace, so leftovers can crowd out"
        " your answer. Delete the ones that are scratch work or extra copies."
        " If one is a deliverable the instruction asks for, keep it and add it"
        " with declare_deliverables. Leave alone any file you did not make."
    )
  if changed:
    text.append(
        "These files existed when you started and have changed since. Graders"
        f" read them too. Do not delete them:\n{_listed(changed)}"
    )
  text.append(FINISH)
  return "\n\n".join(text)


class GateRelay(taskbridge.Relay):
  """The task relay, plus the routes the agent's tools use to reach the gate.

  - `POST {url}/gate/declare`: `{"deliverables": [...]}` -> `Gate.declare`.
  - `POST {url}/gate/check`: `{"reason"}` -> `Gate.early_check`.
  - `POST {url}/gate/note`: `{"text"}` -> logs a line, e.g. a clock warning.
  - `POST {url}/<route>` for each of `routes`, e.g. the review's reports
    (`review.Review.routes`): the JSON object -> the route's handler.
  """

  def __init__(
      self,
      session: taskbridge.Session,
      gate: Gate,
      routes: dict[str, Any] | None = None,
  ):
    super().__init__(session)
    self.gate = gate
    self.routes = routes or {}

  async def _route(self, method, path, query, headers, body):
    prefix = f"/{self.token}/"
    route = path[len(prefix) :] if path.startswith(prefix) else ""
    handler = self.routes.get(route)
    if handler is None and not route.startswith("gate/"):
      return await super()._route(method, path, query, headers, body)
    try:
      fields = json.loads(body or b"{}")
    except ValueError:
      fields = None
    if method != "POST" or not isinstance(fields, dict):
      return (
          400,
          {"Content-Type": "application/json"},
          b'{"error": "POST a JSON object"}',
      )
    if handler is not None:
      result = await handler(fields)
    elif route == "gate/declare":
      result = await self.gate.declare(fields.get("deliverables"))
    elif route == "gate/check":
      result = await self.gate.early_check(str(fields.get("reason") or ""))
    elif route == "gate/note":
      await self.gate.log(str(fields.get("text") or "")[:1000])
      result = {"ok": True}
    else:
      return 404, {}, b""
    return (
        200,
        {"Content-Type": "application/json"},
        json.dumps(result).encode(),
    )

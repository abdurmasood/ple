"""What the agent writes in one go, and how many steps and tokens it spends.

Issue 6. Every step re-sends the conversation, and the model pays for each
character it writes. In the Hydrogen runs the agent often sent its whole
document-building script again to change one sentence: a big write that
repeats an earlier one. The agent's instructions now say to edit instead;
this module logs what it still writes in one go, so runs can be compared:

- a big write is one tool call that sends at least `BIG_CHARS` characters:
  a `write`'s content, an `edit`'s old and new text, or a `bash` command;
- a rewrite is a big `write` or `bash` call whose lines mostly
  (`REPEAT_SHARE`) appeared in an earlier big write of the same
  conversation, or that writes a file an earlier big write wrote whole. A big
  edit is never a rewrite: it changes only part of a file.

Each big write is logged as a `writes:` line, and each conversation's steps
and tokens as a `usage:` line, which tools/runlog.py shows in the run log.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

# About 2,500 tokens. Hydrogen's memo runs had 1 to 3 calls this big each.
BIG_CHARS = 10_000
REPEAT_SHARE = 0.5
# `cat > /tmp/x.py << 'EOF'` and the like: the file a bash command writes.
REDIRECT = re.compile(r"(?:^|\s)(?:cat|tee)?\s*>\s*['\"]?([^\s'\";|&<>]+)['\"]?\s*<<")
TEE = re.compile(r"\btee\s+(?:-a\s+)?['\"]?([^\s'\";|&<>]+)")


def sent(tool: str, args: Any) -> tuple[int, str]:
  """What one tool call sends: its size in characters, and the file it writes.

  Args:
    tool: Pi's tool name, e.g. `write`, `edit` or `bash`.
    args: The call's arguments.

  Returns:
    `(characters, path)`; the path is "" when the call names no file, and
    the size is 0 for tools that write nothing.
  """
  if not isinstance(args, dict):
    return 0, ""
  if tool == "write":
    return len(str(args.get("content") or "")), str(args.get("path") or "")
  if tool == "edit":
    edits = args.get("edits")
    if not isinstance(edits, list):  # older pi: one oldText and newText
      edits = [args]
    size = sum(
        len(str(e.get("oldText") or "")) + len(str(e.get("newText") or ""))
        for e in edits
        if isinstance(e, dict)
    )
    return size, str(args.get("path") or "")
  if tool == "bash":
    command = str(args.get("command") or "")
    found = REDIRECT.search(command) or TEE.search(command)
    return len(command), found.group(1) if found else ""
  return 0, ""


def _lines(text: str) -> set[str]:
  return {line.strip() for line in text.splitlines() if len(line.strip()) > 3}


def _text(tool: str, args: dict[str, Any]) -> str:
  if tool == "write":
    return str(args.get("content") or "")
  if tool == "edit":
    edits = args.get("edits") if isinstance(args.get("edits"), list) else [args]
    return "\n".join(str(e.get("newText") or "") for e in edits if isinstance(e, dict))
  return str(args.get("command") or "")


class Writes:
  """One conversation's big writes, to tell a rewrite from new work."""

  def __init__(self) -> None:
    self.seen: set[str] = set()  # lines of earlier big writes
    self.paths: set[str] = set()  # files earlier big writes wrote whole
    self.big = self.rewrites = self.chars = 0

  def see(self, tool: str, args: Any) -> str:
    """Notes one tool call; returns its log text when it is a big write, else ""."""
    size, path = sent(tool, args)
    if size < BIG_CHARS:
      return ""
    lines = _lines(_text(tool, args))
    repeated = len(lines & self.seen) / len(lines) if lines else 0.0
    again = tool != "edit" and path and path in self.paths
    self.big += 1
    self.chars += size
    text = f"big {tool}, {size:,} characters"
    if path:
      text += f", {path}"
    # an edit changes part of a file: big, but never a rewrite
    rewrite = tool != "edit" and (again or repeated >= REPEAT_SHARE)
    if rewrite:
      self.rewrites += 1
    text += f"; {'rewrite' if rewrite else 'new'}: "
    text += "the same file again, " if again else ""
    text += f"{repeated:.0%} of its lines were sent before"
    self.seen |= lines
    if path and tool != "edit":
      self.paths.add(path)
    return text


def usage_line(role: str, replies: int, tokens_in: int, tokens_out: int, thinking: int | None,
               big: int, rewrites: int) -> str:
  """The `usage:` line for one conversation: its steps and tokens, as JSON."""
  record = {
      "replies": replies,
      "input": tokens_in,
      "output": tokens_out,
      "thinking": thinking,
      "big_writes": big,
      "rewrites": rewrites,
  }
  return f"usage: {role} {json.dumps(record)}"


async def log(session: Any, text: str, limit: int = 2000) -> None:
  """Logs one line to the serve log and the task log."""
  line = text[:limit]
  print(line, file=sys.stderr, flush=True)
  await session.log(line)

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

"""What the task's container has installed, and what the agent finds missing.

Each kind of task comes with its own container: one has Python 3.11 and
LibreOffice, another Python 3.13 and FreeCAD, another Python and nothing else.
Agents spend steps finding out, and steps fail on a package that is not there.

Before the agent starts, `describe` runs `PROBE` once in the task container: the
Python on the PATH, its version and packages, which modules agents often reach
for it can import, and which common programs are on the PATH. The result goes
into the agent's system prompt (`agent_text`) and the log as one
`tools: installed: ...` line. The probe writes nothing.

While the agent works, `missing_in` reads each bash result for a Python package,
program or Node module that was not found, which the harness logs as a
`tools: missing <kind> <name>` line, so runs can be compared by what they lacked.
"""

from __future__ import annotations

import dataclasses
import re
import sys
from typing import Any

import taskbridge

PROBE_TIMEOUT_SEC = 60
# Python modules agents often reach for, by import name, with the name the agent
# knows them by when that differs.
MODULES = {
    "numpy": "",
    "pandas": "",
    "scipy": "",
    "matplotlib": "",
    "openpyxl": "",
    "xlrd": "",
    "xlsxwriter": "",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "odf": "odfpy",
    "pypdf": "",
    "PyPDF2": "",
    "pdfplumber": "",
    "pdfminer": "pdfminer.six",
    "fitz": "PyMuPDF",
    "pypdfium2": "",
    "reportlab": "",
    "fpdf": "fpdf2",
    "PIL": "Pillow",
    "cv2": "OpenCV",
    "ezdxf": "",
    "ifcopenshell": "",
    "shapely": "",
    "sympy": "",
    "networkx": "",
    "yaml": "PyYAML",
    "lxml": "",
    "bs4": "beautifulsoup4",
    "markdown": "",
    "pint": "",
    "trimesh": "",
    "plotly": "",
}
# Programs agents often reach for: the name the agent knows, and its commands.
PROGRAMS = {
    "LibreOffice": ("soffice", "libreoffice"),
    "FreeCAD": ("freecadcmd", "FreeCADCmd"),
    "pdftotext": ("pdftotext",),
    "pdftoppm": ("pdftoppm",),
    "qpdf": ("qpdf",),
    "Ghostscript": ("gs",),
    "ImageMagick": ("convert", "magick"),
    "pandoc": ("pandoc",),
    "unzip": ("unzip",),
    "zip": ("zip",),
    "7z": ("7z",),
    "sqlite3": ("sqlite3",),
    "jq": ("jq",),
    "node": ("node",),
    "java": ("java",),
    "gcc": ("gcc",),
    "tesseract": ("tesseract",),
    "git": ("git",),
}
# At most this many package names go to the agent.
MAX_PACKAGES = 150

# Runs from / so that nothing in the workspace shadows a module, and the
# Python part reads files only.
PROBE = r"""cd / || exit 1
PY=""
for p in python3 python; do
  if command -v "$p" >/dev/null 2>&1; then PY=$(command -v "$p"); break; fi
done
echo "@python $PY"
if [ -n "$PY" ]; then
"$PY" - <<'PYEOF' 2>&1
import importlib.util, sys
print("@version", sys.version.split()[0])
names = set()
try:
    from importlib import metadata
    for d in metadata.distributions():
        try:
            name = (d.metadata.get("Name") or "").strip()
        except Exception:
            name = ""
        if name:
            names.add(name)
except Exception:
    pass
print("@packages", " ".join(sorted(names, key=str.lower)))
have = []
for m in "@MODULES@".split():
    try:
        ok = importlib.util.find_spec(m) is not None
    except Exception:
        ok = False
    have.append(("+" if ok else "-") + m)
print("@modules", " ".join(have))
PYEOF
fi
for c in @COMMANDS@; do
  command -v "$c" >/dev/null 2>&1 && printf '@program %s\n' "$c"
done
true
""".replace("@MODULES@", " ".join(MODULES)).replace(
    "@COMMANDS@", " ".join(c for cs in PROGRAMS.values() for c in cs)
)

# A Python module that is not installed: "ModuleNotFoundError: No module named
# 'fitz'", or "python3: No module named pdfplumber" from `python3 -m`.
_NO_MODULE = re.compile(r"No module named '?([A-Za-z_][\w.]*)'?")
# A program that is not on the PATH: bash's "bash: line 1: unzip: command not
# found", and dash's "sh: 1: unzip: not found".
_NO_PROGRAM = (
    re.compile(
        r"(?m)^[\w/.-]*?sh(?:: line \d+)?: ([\w.+-]+): command not found"
    ),
    re.compile(r"(?m)^[\w/.-]*?sh: \d+: ([\w.+-]+): not found"),
)
# A Node package, not a path: "Error: Cannot find module 'pdf-parse'".
_NO_NODE_MODULE = re.compile(r"Cannot find module '([^'./][^']*)'")


@dataclasses.dataclass
class Found:
  """What the probe found in the task's container."""

  python: str = ""  # the Python on the PATH, "" when there is none
  version: str = ""
  packages: list[str] = dataclasses.field(default_factory=list)
  modules: dict[str, bool] = dataclasses.field(default_factory=dict)
  programs: list[str] = dataclasses.field(default_factory=list)  # commands


def parse(output: str) -> Found:
  """Reads the probe's output.

  Args:
    output: What `PROBE` printed.

  Returns:
    What it found.

  Raises:
    ValueError: If the output is not the probe's.
  """
  found, seen = Found(), False
  for line in output.splitlines():
    key, _, value = line.strip().partition(" ")
    value = value.strip()
    if key == "@python":
      found.python, seen = value, True
    elif key == "@version":
      found.version = value
    elif key == "@packages":
      found.packages = value.split()
    elif key == "@modules":
      found.modules = {m[1:]: m[0] == "+" for m in value.split() if len(m) > 1}
    elif key == "@program" and value:
      found.programs.append(value)
  if not seen:
    raise ValueError(f"the probe printed no Python line: {output[:200]!r}")
  return found


def _named(label: str, names: tuple[str, ...] | list[str]) -> str:
  """`label`, followed by `names` in brackets unless they only repeat it."""
  return label if list(names) == [label] else f"{label} ({', '.join(names)})"


def agent_text(found: Found) -> str:
  """Returns the lines that tell the agent what its container has.

  Args:
    found: What the probe found.

  Returns:
    A few lines for the system prompt.
  """
  lines = [
      "What the task's container has, as the harness found at the start, so"
      " there is no need to check:"
  ]
  if found.python:
    packages = found.packages[:MAX_PACKAGES]
    more = len(found.packages) - len(packages)
    listed = ", ".join(packages) + (f" and {more} more" if more else "")
    count = len(found.packages)
    lines.append(
        f"- Python {found.version or '(version unknown)'} ({found.python})"
        f" with {count} package{'s' if count != 1 else ''}"
        + (f": {listed}." if packages else ".")
    )
    absent = [
        _named(label, [name]) if label else name
        for name, label in MODULES.items()
        if found.modules.get(name) is False
    ]
    if absent:
      lines.append(f"- Python modules not installed: {', '.join(absent)}.")
  else:
    lines.append("- No Python on the PATH.")
  have = set(found.programs)
  present = [
      _named(label, [c for c in cmds if c in have])
      for label, cmds in PROGRAMS.items()
      if have & set(cmds)
  ]
  absent = [
      _named(label, cmds)
      for label, cmds in PROGRAMS.items()
      if not have & set(cmds)
  ]
  if present:
    lines.append(f"- Programs: {', '.join(present)}.")
  else:
    lines.append("- Programs: none of the common ones.")
  if absent:
    lines.append(f"- Programs not found: {', '.join(absent)}.")
  lines.append(
      "It has no internet, so nothing else can be installed. Your own tools"
      " work whatever is installed: read_document (PDF, Word, Excel,"
      " PowerPoint, email), view (PDF pages and images, zoomed in) and"
      " inspect_cad (DXF, IFC, FreeCAD). Python's standard library (zipfile,"
      " csv, json, xml) reads many formats too."
  )
  return "\n".join(lines)


def summary(found: Found) -> str:
  """Returns the `installed:` log line's text, e.g. `Python 3.12.1, 3 packages`."""
  if found.python:
    count = len(found.packages)
    head = (
        f"Python {found.version or '?'}, {count} package"
        f"{'s' if count != 1 else ''}"
    )
  else:
    head = "no Python"
  return f"{head}; programs: {', '.join(found.programs) or 'none'}"


async def log(session: taskbridge.Session, text: str, limit: int = 2000) -> None:
  """Logs one `tools:` line to the serve log and the task log."""
  line = f"tools: {text}"[:limit]
  print(line, file=sys.stderr, flush=True)
  await session.log(line)


async def describe(session: taskbridge.Session) -> str:
  """Checks what the task's container has, logs it and returns the agent text.

  A failed check is logged and costs the agent nothing but this text.

  Args:
    session: Active task session.

  Returns:
    `agent_text` of what was found, or "" when the check failed.

  Raises:
    taskbridge.Cancelled: If the task is cancelled meanwhile.
  """
  try:
    result = await session.exec(PROBE, timeout_sec=PROBE_TIMEOUT_SEC)
    if result.get("timed_out"):
      raise ValueError(f"it took over {PROBE_TIMEOUT_SEC} s")
    found = parse(str(result.get("output") or ""))
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    await log(
        session,
        f"installed: unknown (the check failed: {type(exc).__name__}:"
        f" {str(exc)[:300]})",
    )
    return ""
  await log(session, f"installed: {summary(found)}")
  return agent_text(found)


def bash_output(event: dict[str, Any]) -> str:
  """Returns the text of a `tool_execution_end` event's result."""
  result = event.get("result")
  if isinstance(result, str):
    return result
  if not isinstance(result, dict):
    return ""
  content = result.get("content")
  if isinstance(content, str):
    return content
  return "\n".join(
      str(block.get("text") or "")
      for block in content or []
      if isinstance(block, dict) and block.get("type") == "text"
  )


def missing_in(text: str) -> list[tuple[str, str]]:
  """Returns the packages and programs a command's output says are missing.

  Args:
    text: The output of one bash call.

  Returns:
    `(kind, name)` pairs, once each, in the order found: kind is "python
    package" (by top-level import name), "program" or "node module".
  """
  found: list[tuple[str, int, str]] = []
  for match in _NO_MODULE.finditer(text):
    found.append(("python package", match.start(), match[1].split(".")[0]))
  for pattern in _NO_PROGRAM:
    for match in pattern.finditer(text):
      found.append(("program", match.start(), match[1]))
  for match in _NO_NODE_MODULE.finditer(text):
    found.append(("node module", match.start(), match[1]))
  pairs: list[tuple[str, str]] = []
  for kind, _, name in sorted(found, key=lambda f: f[1]):
    if (kind, name) not in pairs:
      pairs.append((kind, name))
  return pairs

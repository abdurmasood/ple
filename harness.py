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

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs one headless Pi session per task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

Pi runs in RPC mode, so one process keeps the conversation while the harness
sends it more than one prompt. When the agent stops, the deliverable gate
(`gate.py`) checks the files the agent declared, sends it back with the
failures for up to `MAX_GATE_ROUNDS` rounds, and then reminds it once about
files it left in the workspace that are not deliverables. Every decision is
logged as a `gate:` line.

When `REVIEW=on` is set and the files pass, the review (`review.py`,
`run_review`) has two more Pi processes check the work: a reviewer, which sees only the instruction, the
files and the project folder, and a referee for disputes. Their findings go
back to the first conversation to fix. The reviewer uses the memo checklist
when every deliverable is a document, and the design checklist otherwise: it
writes its own rule list and runs its own sums, then compares them with the
package. If a correction leaves the files failing the gate, the harness puts
back the last version that passed. The reviewer and the referee may use a
share of the first conversation's tokens (`REVIEW_TOKEN_SHARE`). Every step
is logged as a `review:` line. The review is off by default: in the Carbon
test round, graded before and after, it raised 3 of 8 scores and lowered 3,
for about a third of each run's tokens (docs/runs.md).
`SAVE_BEFORE_REVIEW=on` writes the work as it stands when the review starts
to the serve log, to measure the review (`tools/before_after.py`).

Before the agent starts, `installed.describe` checks once what the task's
container has (its Python, packages and common programs) and adds it to the
system prompt, so the agent need not spend steps finding out. Each package or
program a bash call then finds missing is logged as a `tools: missing` line.
The agent's `read_document` tool reads PDF, Office and email files with the
harness's own packages (`documents.py`), its `view` tool shows a PDF page or an
image whole or zoomed in (`views.py`), and its `inspect_cad` tool reports what
is in a DXF, IFC or FreeCAD file (`cad.py`), whatever the container has.

Before the agent starts, the file list (`labels.py`, issue 3) gives each file
in the workspace a row: its type, the label lines at its start and end, the
files that name it and its look-alikes, then what a helper conversation (a
third Pi process, reading only, with `label-tools.ts`) found it to be. The
list goes to the task container's /tmp, and the agent is told to check a
file's row before citing it; the review's reviewer and referee are told where
it is too. After the gate passes, one reminder names risky
citations and relevant files never opened. Every step is logged as a
`labels:` line. It is off unless `LABELS=on` is set, and `LABELS=basic` skips
the helper.

The agent is told to edit a file rather than write it again. Each tool call
that sends a big block of text is logged as a `writes:` line, and each
conversation's steps and tokens as a `usage:` line (`writes.py`).

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import math
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

import cad
import documents
import gate
import installed
import labels
import review
import taskbridge
import views
import writes

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json; the pinned copy first, then one on PATH
_LOCAL_PI = HERE / "node_modules" / ".bin" / "pi"
PI = (
    str(_LOCAL_PI)
    if _LOCAL_PI.exists()
    else (shutil.which("pi") or str(_LOCAL_PI))
)
# Pi's settings.json. httpIdleTimeoutMs: how long Pi waits for a reply to
# start, and between its parts. Pi's default, 5 minutes, is shorter than a
# Gemini model can think about a long conversation before it sends anything:
# Pi then gave up and sent the same request again, and tasks stalled. Wait as
# long as the model proxy and the network sidecar do, 30 minutes.
MODEL_WAIT_MS = 30 * 60 * 1000
PI_SETTINGS = {
    "defaultProjectTrust": "never",
    "quietStartup": True,
    "cacheWarming": "off",
    "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
    "httpIdleTimeoutMs": MODEL_WAIT_MS,
}
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
CATALOG_TIMEOUT_SEC = 30
# The deliverable gate: rounds of sending the agent back with failing files,
# and the time a round needs to be worth starting.
MAX_GATE_ROUNDS = 3
MIN_ROUND_SEC = 180
CHECK_TIMEOUT_SEC = 120
# The review (review.py): whether it runs, the reviewer's and the referee's
# tokens as a share of the first pass's, the share of those the first check
# may use, how far before a limit a reviewer is told to report, and the time
# the review needs to start.
# Off unless REVIEW is set to something other than "off", e.g. REVIEW=on.
REVIEW_ON = os.environ.get("REVIEW", "off").strip().lower() != "off"
# Whether to write the work as it stands when the review starts to the serve
# log (`review.save_before`), so tools/before_after.py can grade it. Off by
# default; `just task` turns it on for test runs.
SAVE_BEFORE_REVIEW = (
    os.environ.get("SAVE_BEFORE_REVIEW", "off").strip().lower() == "on"
)
try:
  REVIEW_TOKEN_SHARE = float(os.environ.get("REVIEW_TOKEN_SHARE") or 1 / 3)
except ValueError:  # a bad value must not stop the harness
  REVIEW_TOKEN_SHARE = 1 / 3
CHECK_SHARE = 0.6
STEER_MARGIN = 0.15
REVIEW_MIN_SEC = 600
REVIEWER_TOOLS = ("read", "bash", "report_findings", "report_backcheck")
REFEREE_TOOLS = ("read", "bash", "rule")
# On a design, the reviewer and the referee also get the harness's readers,
# which change nothing, and the reviewer re-checks more cases when this share
# of its check's tokens is left after its four steps.
READER_TOOLS = ("read_document", "view", "inspect_cad")
MORE_CASES_SHARE = 0.4
# On a design, the reviewer's own rule list (the check's first step) may use
# this share of the check's tokens, so the rest is left for checking the
# package. On Carbon's cooling-water run it had no limit of its own: it
# opened nearly every project file, used the whole check, and the package
# was never checked.
OWN_RULES_SHARE = 0.25
# how long pi gets to exit after its input closes
CLOSE_TIMEOUT_SEC = 5
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
# Models pi 1.1.0's catalog does not know, with the limits pi 1.7.0's catalog
# gives them. No `reasoning` flag: pi then sends no thinking settings, and the
# model proxy asks Gemini 3 and later for their highest level (`HIGH`).
KNOWN_LIMITS = {
    "gemini-4-hydrogen": {
        "input": ["text", "image"],
        "contextWindow": 1048576,
        "maxTokens": 65536,
    },
    "gemini-4-neon": {
        "input": ["text", "image"],
        "contextWindow": 1048576,
        "maxTokens": 65536,
    },
    "gemini-4-carbon": {
        "input": ["text", "image"],
        "contextWindow": 1048576,
        "maxTokens": 65536,
    },
}
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access.{clock}\n\n"
    "Read the whole instruction and the files it points to. Then, before other"
    " work, call declare_deliverables with every file the instruction asks you"
    " to deliver: its path, its type and the parts it must hold. Write a"
    " complete first version of each deliverable early, even if rough, and"
    " improve it in place: a run that ends without its files scores nothing."
    " Put every deliverable exactly where and in the format the instruction"
    " asks, and check what you wrote. Keep your scripts and scratch files"
    " outside {workdir}, for example in /tmp: graders read every file you"
    " create or change in the workspace.\n\n"
    "Every character you write costs time and money. To change a file you"
    " already wrote, including your own scripts, use edit on the part that"
    " changes; do not write the whole file again. Keep each edit's oldText"
    " short: only the lines that change, plus a line or two around them if"
    " needed to make it unique. Save a long script to a file"
    " outside {workdir} once, then edit it and run it, rather than pasting it"
    " into bash each time.\n\n"
    "When you stop, the harness checks each declared file and may send you"
    " back with what fails. Finish with a short summary of what you delivered"
    " and where."
)
CLOCK = (
    " You have about {minutes} minutes; the harness tells you how much time is"
    " left as you work and stops you at the limit."
)


def note(
    workdir: str, run_for: float | None, has: str = "", files: str = ""
) -> str:
  """Returns the system prompt addition for a task, with its time budget.

  Args:
    workdir: The task's working directory.
    run_for: Seconds until the harness stops Pi, or `None` without a limit.
    has: What the task's container has (`installed.describe`), or "".
    files: Where the file list is (`labels.FileList.agent_note`), or "".

  Returns:
    `NOTE`, filled in, then `has` and `files`.
  """
  if run_for is None:
    clock = ""
  else:
    clock = CLOCK.format(minutes=max(1, int(run_for // 60)))
  text = NOTE.format(workdir=workdir, clock=clock)
  return "\n\n".join(part for part in (text, has, files) if part)


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with its `KNOWN_LIMITS` entry or, failing
  that, `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    limits = KNOWN_LIMITS.get(model, UNKNOWN_MODEL)
    config["models"] = [{"id": model, "name": model, **limits}]
    models.write_text(json.dumps({"providers": {name: config}}))
  (agent_dir / "settings.json").write_text(json.dumps(PI_SETTINGS))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(
      self,
      session: taskbridge.Session,
      model: str,
      *,
      prefix: str = "pi: ",
      final: bool = True,
  ):
    """Starts the count.

    Args:
      session: Active task session.
      model: The model's name, for usage reports.
      prefix: Prefix of this run's lines in the task log.
      final: Whether its replies are the task's final message: only the
        first conversation's are, not the reviewer's or the referee's.
    """
    self.session, self.model, self.replies = session, model, 0
    self.prefix, self.final = prefix, final
    self.tokens = 0  # input (cached included) and output, so far
    self.tokens_in = self.tokens_out = 0
    self.thinking: int | None = None  # when the model reports it
    self.writes = writes.Writes()
    # async callback with each reply's message_end, after its usage, and with
    # each turn_end, once the reply's tool calls have run
    self.watch: Any = None

  async def report(self) -> None:
    """Logs this conversation's steps, tokens and big writes, if it replied."""
    if not self.replies:
      return
    line = writes.usage_line(
        self.prefix.rstrip(": "),
        self.replies,
        self.tokens_in,
        self.tokens_out,
        self.thinking,
        self.writes.big,
        self.writes.rewrites,
    )
    with contextlib.suppress(Exception):  # a log line must not cost the task
      await writes.log(self.session, line)

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if self.final and text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        await self.session.log(
            f"{self.prefix}model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      tokens_in = u.get("input", 0) + u.get("cacheRead", 0)
      tokens_in += u.get("cacheWrite", 0)
      self.tokens += tokens_in + u.get("output", 0)
      self.tokens_in += tokens_in
      self.tokens_out += u.get("output", 0)
      if isinstance(u.get("reasoning"), int):
        self.thinking = (self.thinking or 0) + u["reasoning"]
      await self.session.usage(
          self.model,
          input_tokens=tokens_in,
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
      if self.watch is not None:
        await self.watch(event)
    elif kind == "turn_end" and self.watch is not None:
      await self.watch(event)
    elif kind == "tool_execution_start":
      args = json.dumps(event.get("args"))[:300]
      await self.session.log(f"{self.prefix}{event.get('toolName')} {args}")
      big = self.writes.see(str(event.get("toolName")), event.get("args"))
      if big:
        await writes.log(self.session, f"writes: {self.prefix}{big}")
    elif kind == "tool_execution_end" and event.get("toolName") == "bash":
      for what, name in installed.missing_in(installed.bash_output(event)):
        await installed.log(self.session, f"missing {what} {name}")
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"{self.prefix}{kind} {json.dumps(event)[:300]}")


class Pi:
  """One Pi process in RPC mode, taking prompts until its input closes.

  Pi keeps the conversation between prompts, so the harness can send the agent
  back after it stops. Like `taskbridge.run_process`, the process is stopped at
  `stop_at` whatever it is doing, and its stderr goes to the task log.
  """

  def __init__(
      self,
      argv: list[str],
      session: taskbridge.Session,
      *,
      env: dict[str, str],
      cwd: str,
      on_event: Any,
      stop_at: float | None,
      log_prefix: str = "pi: ",
  ):
    """Prepares the process; `async with` starts and stops it.

    Args:
      argv: Pi's command line, with `--mode rpc`.
      session: Active task session.
      env: Pi's environment.
      cwd: Pi's working directory.
      on_event: Async callback for each event Pi emits.
      stop_at: `time.monotonic()` value at which Pi is stopped, or `None`.
      log_prefix: Prefix for the lines Pi writes to stderr, in the task log.
    """
    self.argv, self.session, self.env, self.cwd = argv, session, env, cwd
    self.on_event, self.stop_at, self.log_prefix = on_event, stop_at, log_prefix
    self.proc: asyncio.subprocess.Process | None = None
    self.stderr: list[str] = []
    self.settled = 0  # agent_settled events so far
    self.ended = False  # its output closed: it exited
    self.stopped = False  # stopped by the clock
    self._ids = itertools.count(1)
    self._waiting: dict[str, asyncio.Future[dict[str, Any]]] = {}
    self._wake = asyncio.Event()
    self._pumps: Any = None

  async def __aenter__(self) -> Pi:
    pipe = asyncio.subprocess.PIPE
    self.proc = await asyncio.create_subprocess_exec(
        *self.argv,
        env=self.env,
        cwd=self.cwd,
        start_new_session=True,
        stdin=pipe,
        stdout=pipe,
        stderr=pipe,
    )
    self._pumps = asyncio.gather(self._pump_out(), self._pump_err())
    return self

  async def __aexit__(self, kind, exc, tb) -> None:
    # On an error or a cancel there is no time to let pi wind down.
    await asyncio.shield(self._close(graceful=kind is None))

  async def _close(self, graceful: bool) -> None:
    """Closes pi's input so it exits, then stops what is left of it."""
    if graceful and not self.stopped and self.proc.returncode is None:
      with contextlib.suppress(Exception):
        self.proc.stdin.close()
      with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(self.proc.wait(), CLOSE_TIMEOUT_SEC)
    await taskbridge._stop(self.proc)  # pylint: disable=protected-access
    with contextlib.suppress(Exception):
      await asyncio.wait_for(self._pumps, 10)

  async def _pump_out(self) -> None:
    """Reads pi's stdout: command responses and session events."""
    try:
      async for line in taskbridge.lines(self.proc.stdout):
        try:
          event = json.loads(line)
        except ValueError:
          continue
        if not isinstance(event, dict):
          continue
        if event.get("type") == "response":
          future = self._waiting.pop(str(event.get("id")), None)
          if future is not None and not future.done():
            future.set_result(event)
          self._wake.set()
          continue
        if event.get("type") == "agent_settled":
          self.settled += 1
          self._wake.set()
        with contextlib.suppress(Exception):
          await self.on_event(event)
    finally:
      self.ended = True
      for future in self._waiting.values():
        if not future.done():
          future.set_exception(EOFError("pi exited"))
      self._waiting.clear()
      self._wake.set()

  async def _pump_err(self) -> None:
    """Sends pi's stderr to the serve log and the task log."""
    async for line in taskbridge.lines(self.proc.stderr):
      text = line.decode("utf-8", "replace").rstrip()
      self.stderr.append(text[:2000])  # a line can be MAX_LINE long
      del self.stderr[:-50]
      print(f"{self.log_prefix}{text}", file=sys.stderr, flush=True)
      if text:
        await self.session.log(f"{self.log_prefix}{text}"[:2000])

  async def _until(self, done: Any) -> bool:
    """Waits until `done()` or pi exits; False if `stop_at` comes first."""
    while not (done() or self.ended):
      left = None if self.stop_at is None else self.stop_at - time.monotonic()
      if left is not None and left <= 0:
        return False
      self._wake.clear()
      if done() or self.ended:
        break
      with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(self._wake.wait(), left)
    return True

  def steer(self, text: str) -> None:
    """Queues a message for the agent's next model call, without waiting."""
    self._send_now({"type": "steer", "message": text})

  def abort(self) -> None:
    """Ends the agent's current run, keeping its conversation, without waiting.

    The prompt in progress returns `settled` once pi has stopped.
    """
    self._send_now({"type": "abort"})

  def _send_now(self, command: dict[str, Any]) -> None:
    """Writes a command and returns: safe inside `on_event`.

    Pi's response is skipped, as one that nobody waits for.
    """
    if self.ended or self.stopped or self.proc is None:
      return
    command = {"id": f"now-{next(self._ids)}", **command}
    with contextlib.suppress(ConnectionError, RuntimeError):
      self.proc.stdin.write(json.dumps(command).encode() + b"\n")

  async def _stop_now(self) -> str:
    """Stops pi because the time is up."""
    self.stopped = True
    left = self.session.time_left()
    await self.session.log(
        f"{self.log_prefix}stopped {max(left or 0, 0):.0f} s before the time"
        " limit"
    )
    stop = taskbridge._stop(self.proc)  # pylint: disable=protected-access
    await asyncio.shield(stop)
    return "stopped"

  async def prompt(self, text: str) -> str:
    """Sends a prompt and waits until the agent stops working on it.

    Args:
      text: The prompt, e.g. the instruction or the gate's failures.

    Returns:
      `settled` when the agent stopped, `exited` when pi exited, `stopped` when
      the clock stopped it, or `refused` when pi refused the prompt.
    """
    if self.stopped:
      return "stopped"
    if self.ended:
      return "exited"
    before = self.settled
    rid = str(next(self._ids))
    future = asyncio.get_running_loop().create_future()
    self._waiting[rid] = future
    command = {"id": rid, "type": "prompt", "message": text}
    try:
      self.proc.stdin.write(json.dumps(command).encode() + b"\n")
      await self.proc.stdin.drain()
    except (ConnectionError, RuntimeError):
      self._waiting.pop(rid, None)
      return "exited"
    if not await self._until(future.done):
      return await self._stop_now()
    if not future.done() or future.exception() is not None:
      return "exited"
    response = future.result()
    if not response.get("success"):
      await self.session.log(
          f"{self.log_prefix}prompt refused: {response.get('error')}"
      )
      return "refused"
    if (response.get("data") or {}).get("disposition") == "handled":
      return "settled"
    if not await self._until(lambda: self.settled > before):
      return await self._stop_now()
    return "settled" if self.settled > before else "exited"


def _left(stop_at: float | None) -> float:
  """Returns the seconds until `stop_at`, or infinity without a limit."""
  return math.inf if stop_at is None else stop_at - time.monotonic()


def _failures(results: list[gate.Checked]) -> str:
  """Describes failing checks in one line for the log."""
  return "; ".join(
      f"{r.item.path}: {r.status} {'; '.join(r.problems)}"
      for r in results
      if r.status != gate.PASS
  )


async def finish(pi: Pi, checks: gate.Gate, stop_at: float | None) -> bool:
  """Runs the deliverable gate after the agent stops.

  Checks the declared files and sends the agent back with the failures, for up
  to `MAX_GATE_ROUNDS` rounds, and only while a round fits before `stop_at`.
  Once every file passes, reminds the agent once about files it made or
  changed that are not deliverables, then checks the files again. When the
  files pass at once and nothing is left over, no prompt is sent. Runs again
  after each of the review's corrections, when it reminds the agent only of
  leftover files it has not been reminded of.

  Args:
    pi: The running Pi, which has settled.
    checks: The gate, holding the declared deliverables.
    stop_at: `time.monotonic()` value at which Pi is stopped, or `None`.

  Returns:
    Whether every declared file passed the last check.
  """
  rounds, reminded = 0, False
  while True:
    left = _left(stop_at)
    if left < 30:
      await checks.log(f"no time left to check ({left:.0f} s); ending")
      return False
    try:
      message, what = await _decide(checks, rounds, reminded, left)
    except taskbridge.Cancelled:
      raise
    # A failure of the gate itself never costs the task: the run ends as is.
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await checks.log(
          f"the check failed, so ending: {type(exc).__name__}: {exc}"
      )
      return False
    if not message:
      await checks.log(what)
      return what.startswith("pass")
    if what.startswith("round"):
      rounds += 1
    else:
      reminded = True
    if _left(stop_at) < MIN_ROUND_SEC:
      await checks.log(
          f"no time to send the agent back ({_left(stop_at):.0f} s left):"
          f" {what}"
      )
      return False
    await checks.log(f"sent back: {what}")
    outcome = await pi.prompt(message)
    if outcome != "settled":
      await checks.log(
          f"the agent did not finish the round ({outcome}); ending"
      )
      return False


async def _decide(
    checks: gate.Gate, rounds: int, reminded: bool, left: float
) -> tuple[str, str]:
  """Checks the deliverables and decides what the gate does next.

  Args:
    checks: The gate.
    rounds: Rounds of failures sent back so far.
    reminded: Whether the leftover reminder has been sent.
    left: Seconds until Pi is stopped.

  Returns:
    `(message, what)`: the prompt to send the agent and a line for the log
    (`round ...` or `leftovers ...`), or no message and the final log line.
  """
  results = await asyncio.wait_for(
      checks.check(), min(CHECK_TIMEOUT_SEC, left - 20)
  )
  failing = [r for r in results if r.status != gate.PASS]
  if checks.declared and not failing:
    counts = f"{len(results)} of {len(results)} pass"
    if not checks.items:
      return "", "pass: nothing declared, nothing to check"
    if reminded:
      return "", f"pass: {counts}"
    found = await checks.leftovers()
    if found is None:
      return "", f"pass: {counts}; no leftover check without a workspace list"
    new, changed = found
    if not new and not changed:
      return "", f"pass: {counts}; no leftover files"
    new = [p for p in new if p not in checks.reminded]
    changed = [p for p in changed if p not in checks.reminded]
    if not new and not changed:
      return "", f"pass: {counts}; no new leftover files"
    checks.reminded.update(new + changed)
    return gate.leftover_prompt(new, changed), (
        f"leftovers: {len(new)} new, {len(changed)} changed:"
        f" {', '.join(new + changed)}"
    )
  if rounds >= MAX_GATE_ROUNDS:
    return "", (
        f"ending after {rounds} rounds, still failing:"
        f" {_failures(results) or 'nothing declared'}"
    )
  if not checks.declared:
    return gate.undeclared_prompt(), f"round {rounds + 1}: nothing declared"
  return gate.failure_prompt(results, rounds + 1, MAX_GATE_ROUNDS), (
      f"round {rounds + 1}: {len(failing)} of {len(results)} fail:"
      f" {_failures(results)}"
  )


def pi_argv(
    extension: str,
    provider_name: str,
    model: str,
    system_note: str,
    tools: tuple[str, ...] | None = None,
) -> list[str]:
  """Returns Pi's command line in RPC mode.

  Args:
    extension: The extension file beside this one, e.g. `task-tools.ts`.
    provider_name: Pi's provider name.
    model: The model's name.
    system_note: Text appended to Pi's system prompt.
    tools: The only tools to enable, with MCP off; `None` for every tool.

  Returns:
    The argument list.
  """
  argv = [
      PI,
      "--mode",
      "rpc",
      "--no-session",
      "-nc",
      "-ns",
      "-np",
      "-na",
      "-e",
      str(HERE / extension),
      "--provider",
      provider_name,
      "--model",
      model,
      "--thinking",
      THINKING,
      "--append-system-prompt",
      system_note,
  ]
  if tools is not None:
    argv += ["--tools", ",".join(tools), "--no-mcp"]
  return argv


def _tokens(n: float) -> str:
  """Formats a token count, e.g. `1.2M` or `350k`."""
  if n >= 1e6:
    return f"{n / 1e6:.1f}M"
  return f"{n / 1e3:.0f}k" if n >= 1e3 else f"{n:.0f}"


def _no_time(stop_at: float | None, need: float, what: str) -> str:
  """Returns why there is no time for a step needing `need` seconds, or ''."""
  left = _left(stop_at)
  return f"no time {what} ({left:.0f} s left)" if left < need else ""


class Launch:
  """Starts the review's other conversations: the same model, reading only.

  They load `review-tools.ts`, which gives them read and bash on the task
  container but no write or edit, and they get no MCP servers. When the
  file list (`labels.py`, issue 3) was built, they are told where it is.
  """

  def __init__(
      self,
      session: taskbridge.Session,
      env: dict[str, str],
      provider_name: str,
      model: str,
      cwd: str,
      files: labels.FileList | None = None,
  ):
    self.session, self.env, self.cwd = session, env, cwd
    self.provider_name, self.model = provider_name, model
    self.files = files

  def file_list(self, referee: bool = False) -> str:
    """The file list's note for the reviewer or the referee, or ""."""
    if self.files is None:
      return ""
    with contextlib.suppress(Exception):  # a note must not cost the review
      return self.files.reviewer_note(referee)
    return ""

  def run(self, role: str) -> Run:
    """A token count for a conversation whose replies are not the answer."""
    return Run(self.session, self.model, prefix=f"{role}: ", final=False)

  def pi(
      self,
      run: Run,
      system_note: str,
      tools: tuple[str, ...],
      stop_at: float | None,
  ) -> Pi:
    """A Pi process for `run`, started by `async with`."""
    argv = pi_argv(
        "review-tools.ts", self.provider_name, self.model, system_note, tools
    )
    return Pi(
        argv,
        self.session,
        env=self.env,
        cwd=self.cwd,
        on_event=run.on_event,
        stop_at=stop_at,
        log_prefix=run.prefix,
    )


class Budget:
  """The review's tokens: the cap on the reviewer and the referee, and use.

  The cap is `REVIEW_TOKEN_SHARE` of the tokens the first pass spent. It
  limits the reviewer and the referee: the first check may use
  `CHECK_SHARE` of it, so the back-check and the referee always have the
  rest. The author's fixes are counted for the log but not capped. Each of
  its steps re-sends its long conversation, so on the first real run its
  fixes alone used most of the cap and left no room for the back-check; and
  stopping it mid-fix could leave the file half done.

  The reviewer or the referee being watched is told to report
  `STEER_MARGIN` of the cap before its limit. Past the limit, its run is
  aborted once the tool calls of its last reply have run, so a report made
  in that reply still counts. A reply without tool calls ends the run
  anyway, and is left alone. A step may have a lower limit of its own, with
  its own margin and message: on a design, the reviewer's own rule list
  (`OWN_RULES_SHARE`).
  """

  def __init__(self, author: Run, launch: Launch, log: Any):
    self.author, self.first = author, author.tokens
    self.cap = int(self.first * REVIEW_TOKEN_SHARE)
    self.reviewer, self.referee = launch.run("reviewer"), launch.run("referee")
    self.reviewer.watch = self.referee.watch = self.check
    self.log = log
    self.pi: Pi | None = None
    self.limit, self.tool = 0.0, ""
    self.margin, self.note, self.told = STEER_MARGIN, "", "report"
    self.steered = self.over_limit = self.aborted = False

  def spent(self) -> int:
    """The capped tokens: the reviewer's and the referee's."""
    return self.reviewer.tokens + self.referee.tokens

  def fixes(self) -> int:
    """The author's tokens since the review started."""
    return self.author.tokens - self.first

  def watch(
      self,
      pi: Pi,
      share: float,
      tool: str,
      *,
      margin: float = STEER_MARGIN,
      note: str = "",
      told: str = "report",
  ) -> None:
    """Keeps `pi` within `share` of the cap, counting all spent so far.

    Args:
      pi: The reviewer or the referee.
      share: Its limit, as a share of the cap.
      tool: The tool it reports through.
      margin: How long before its limit it is told to finish, as a share of
        the cap.
      note: What it is told then; by default, to report through `tool`.
      told: What it was told, for the log.
    """
    self.pi, self.limit, self.tool = pi, share * self.cap, tool
    self.margin, self.told = margin, told
    self.note = note or review.budget_note(tool)
    self.steered = self.over_limit = self.aborted = False

  async def check(self, event: dict[str, Any]) -> None:
    """`Run.watch` for the reviewer and the referee."""
    if self.pi is None:
      return
    if event.get("type") == "turn_end":
      if self.over_limit and not self.aborted:
        self.aborted = True
        self.pi.abort()
        await self.log(
            f"stopped the {self.pi.log_prefix.rstrip(': ')} at the token"
            f" limit: {_tokens(self.spent())} of {_tokens(self.limit)}"
        )
      return
    if (event.get("message") or {}).get("stopReason") != "toolUse":
      return
    spent = self.spent()
    if spent >= self.limit:
      self.over_limit = True
    elif not self.steered and spent >= self.limit - self.margin * self.cap:
      self.steered = True
      self.pi.steer(self.note)
      await self.log(
          f"told the {self.pi.log_prefix.rstrip(': ')} to {self.told}:"
          f" {_tokens(spent)} of {_tokens(self.limit)} tokens spent"
      )

  def over(self) -> str:
    """Returns why no new reviewer or referee turn may start, or ''."""
    spent = self.spent()
    if spent < self.cap:
      return ""
    return f"token cap ({_tokens(spent)} of {_tokens(self.cap)})"

  def line(self) -> str:
    """The tokens the review used, for its last log line."""
    return (
        f"tokens: reviewer {_tokens(self.reviewer.tokens)}, referee"
        f" {_tokens(self.referee.tokens)}; {_tokens(self.spent())} of their"
        f" cap {_tokens(self.cap)}, {REVIEW_TOKEN_SHARE:.0%} of the first"
        f" pass's {_tokens(self.first)}; author's fixes"
        f" {_tokens(self.fixes())}; {_tokens(self.spent() + self.fixes())} in"
        " all"
    )


async def _guarded(
    guard: review.Guard, state: review.Review, turn: Any
) -> str:
  """Runs a reviewer's or referee's turn, then undoes what it changed."""
  await guard.before()
  outcome = await turn()
  try:
    undone = await guard.after()
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    undone = f"could not compare the workspace: {type(exc).__name__}: {exc}"
  if undone:
    await state.log(f"workspace after the {state.phase}: {undone}")
  return outcome


async def run_review(
    author: Pi,
    author_run: Run,
    checks: gate.Gate,
    state: review.Review,
    launch: Launch,
    stop_at: float | None,
) -> None:
  """Has the finished deliverable reviewed and corrected (issues 2 and 5).

  Runs when the gate has passed, with the memo checklist when every declared
  deliverable is a document and the design checklist otherwise; the steps
  are in review.py. Stops early when the reviewer finds nothing, at the token
  cap (`Budget`), or when time is short: each of the author's corrections
  needs `MIN_ROUND_SEC`, and the reviewer stops in time to leave one. A
  failure of the review itself never costs the task: the run ends with the
  files as they are, or as they last passed the gate (`_keep_good`).

  Args:
    author: The first conversation's Pi, which has settled.
    author_run: Its token count.
    checks: The gate, holding the declared deliverables.
    state: The review's state, which the relay's review routes update.
    launch: Starts the reviewer and the referee.
    stop_at: `time.monotonic()` value at which Pi is stopped, or `None`.
  """
  budget = Budget(author_run, launch, state.log)
  state.kind, skip = review.checklist(checks.items)
  if not skip and _left(stop_at) < REVIEW_MIN_SEC:
    skip = f"no time ({_left(stop_at):.0f} s left)"
  if not skip and budget.cap <= 0:
    skip = "no token budget"
  if skip:
    await state.log(f"skipped: {skip}")
    return
  design = "; design checklist" if state.kind == review.DESIGN else ""
  await state.log(
      f"started: {', '.join(i.path for i in checks.items)}{design}; cap"
      f" {_tokens(budget.cap)} tokens"
  )
  if SAVE_BEFORE_REVIEW:
    try:
      saved = await review.save_before(checks)
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      saved = f"failed: {type(exc).__name__}: {exc}"
    await state.log(f"copy before the review: {saved}")
  try:
    why = await _review(author, checks, state, launch, budget, stop_at)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    why = f"the review failed: {type(exc).__name__}: {exc}"
    if state.phase in (review.CORRECT, review.LAST):
      put_back = await _keep_good(checks, state, "failure")
      why += f"; {put_back}" if put_back else ""
  await state.log(f"ended: {why}; {budget.line()}")
  await budget.reviewer.report()
  await budget.referee.report()


async def new_reviewer(
    checks: gate.Gate,
    launch: Launch,
    budget: Budget,
    stop: float | None,
    design: bool = False,
) -> tuple[Pi, str]:
  """Makes the reviewer's scratch folder in the task container, and its Pi.

  Args:
    checks: The gate, holding the declared deliverables.
    launch: Starts the review's conversations.
    budget: The review's tokens.
    stop: `time.monotonic()` value at which the reviewer is stopped.
    design: Whether it uses the design checklist.

  Returns:
    `(reviewer, scratch)`: the reviewer, started by `async with`, and its
    scratch folder, which the referee shares.
  """
  scratch = f"/tmp/review-{secrets.token_hex(4)}"
  await checks.session.exec(f"mkdir -p {scratch}", timeout_sec=60)
  apps = bool(checks.session.mcp_servers)  # records the review cannot open
  reviewer = launch.pi(
      budget.reviewer,
      review.reviewer_note(
          checks.workdir, scratch, apps, design, launch.file_list()
      ),
      REVIEWER_TOOLS + (READER_TOOLS if design else ()),
      stop,
  )
  return reviewer, scratch


async def run_check(
    reviewer: Pi,
    checks: gate.Gate,
    state: review.Review,
    budget: Budget,
    guard: review.Guard,
    stop_at: float | None = None,
) -> str:
  """The review's first step: the reviewer checks the finished deliverable.

  In a few requests (`check_steps`), each but the design's first ending in a
  report that replaces the last. When the last report is empty, or never
  comes, the last list that was not empty stands. On a design, the first
  step, the reviewer's own rule list, may use `OWN_RULES_SHARE` of the
  check's tokens: near that it is told to write the list, and past it the
  step is stopped, but the check goes on. When `MORE_CASES_SHARE` of the
  check's tokens is left, and the time, it is asked to re-check more cases.
  `tools/check_saved.py` also runs this step on its own, on deliverables
  saved from earlier runs, to measure the reviewer.

  Args:
    reviewer: The reviewer's Pi, started.
    checks: The gate, holding the declared deliverables.
    state: The review's state; its findings are in `state.findings`, and its
      checklist in `state.kind`.
    budget: The review's tokens.
    guard: Undoes what the reviewer's commands change in the workspace.
    stop_at: `time.monotonic()` value at which Pi is stopped, or `None`.

  Returns:
    How the reviewer's turn ended (see `Pi.prompt`).
  """
  state.phase = review.CHECK
  steps = await check_steps(checks, state.kind)
  design = state.kind == review.DESIGN
  own_rules = CHECK_SHARE * OWN_RULES_SHARE
  if design:
    budget.watch(
        reviewer,
        own_rules,
        "",
        # told at the same share of its limit as the whole check is
        margin=own_rules * STEER_MARGIN / CHECK_SHARE,
        note=review.OWN_RULES_NOTE,
        told="write its rule list",
    )
  else:
    budget.watch(reviewer, CHECK_SHARE, "report_findings")
  kept, kept_at, outcome, n = [], 0, "", 0

  def spent() -> bool:
    return (
        outcome != "settled"
        or budget.aborted
        or budget.spent() >= budget.limit
    )

  for n, (label, ask) in enumerate(steps, 1):
    if design and n == 2:
      await state.log(
          f"check: step 1 used {_tokens(budget.spent())} of its"
          f" {_tokens(budget.limit)} tokens"
      )
      if budget.spent() < CHECK_SHARE * budget.cap:
        # the rest of the check: a stop at step 1's limit does not end it
        budget.watch(reviewer, CHECK_SHARE, "report_findings")
    if n > 1 and spent():
      break
    if design:
      await state.log(f"check: step {n} of {len(steps)}: {label}")
    outcome = await _guarded(
        guard, state, lambda ask=ask: reviewer.prompt(ask())
    )
    if state.findings:
      kept, kept_at = list(state.findings), n
  if design and not spent():
    left = budget.limit - budget.spent()
    why = _no_time(stop_at, 3 * MIN_ROUND_SEC, "for more cases")
    if not why and left < MORE_CASES_SHARE * budget.limit:
      why = (
          f"{_tokens(left)} of the check's {_tokens(budget.limit)} tokens"
          " left"
      )
    if why:
      await state.log(f"check: no more cases: {why}")
    else:
      n += 1
      await state.log(f"check: more cases: {_tokens(left)} tokens left")
      outcome = await _guarded(
          guard, state, lambda: reviewer.prompt(review.more_cases_prompt())
      )
      if state.findings:
        kept, kept_at = list(state.findings), n
  if kept and not state.findings:
    state.findings = kept
    listed = json.dumps([f.report() for f in kept])
    await state.log(
        f"findings: {len(kept)} kept from step {kept_at}, as step {n}"
        f" reported none: {listed}",
        limit=20000,
    )
  return outcome


async def check_steps(
    checks: gate.Gate, kind: str
) -> list[tuple[str, Any]]:
  """The reviewer's requests in the check, as `(label, prompt maker)`.

  Memo: judge the file's own text, then check its records. Design: its own
  rule list, then the rules, the sums of one case, and the format.
  """
  docs = await review.documents(checks)
  instruction = checks.session.instruction
  if kind != review.DESIGN:
    return [
        ("text", lambda: review.check_prompt(instruction, docs)),
        ("records", review.records_prompt),
    ]
  paths = [i.path for i in checks.items]
  return [
      (
          "own rule list",
          lambda: review.own_rules_prompt(instruction, paths, OWN_RULES_SHARE),
      ),
      ("rules", lambda: review.rules_prompt(docs)),
      ("sums, one case", review.sums_prompt),
      ("format", review.format_prompt),
  ]


async def _keep_good(checks: gate.Gate, state: review.Review, what: str) -> str:
  """After a correction: puts back the last version that passed the gate.

  Checks the declared files; when any fails, puts back the declaration, the
  files and the final message that `review.keep` copied before the
  correction. A failure here leaves the files as they are.

  Args:
    checks: The gate.
    state: The review's state, holding the copy (`state.good`).
    what: The step, for the log, e.g. `correction`.

  Returns:
    Why the review ended, when the copy was put back, else ''.
  """
  if state.good is None:
    return ""
  left = checks.session.time_left()
  wait = CHECK_TIMEOUT_SEC
  if left is not None:
    wait = min(wait, left - 30)
  if wait < 5:
    await state.log(
        f"no time to check the files after the {what}, so they stay as they"
        " are"
    )
    return ""
  try:
    results = await asyncio.wait_for(checks.check(), wait)
    if all(r.status == gate.PASS for r in results):
      return ""
    done = await review.restore(checks, state.good)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    await state.log(
        f"could not check or put back the files after the {what}, so they"
        f" stay as they are: {type(exc).__name__}: {exc}"
    )
    return ""
  await state.log(
      f"restored the last version that passed the gate: {done}. After the"
      f" {what}: {_failures(results)}"
  )
  return f"restored the version before the {what}, as the files failed the gate"


async def _review(
    author: Pi,
    checks: gate.Gate,
    state: review.Review,
    launch: Launch,
    budget: Budget,
    stop_at: float | None,
) -> str:
  """The review's steps (see review.py); returns why it ended."""
  session = checks.session
  guard = review.Guard(checks)
  paths = [i.path for i in checks.items]
  apps = bool(session.mcp_servers)  # records the review cannot open
  stop = None if stop_at is None else stop_at - MIN_ROUND_SEC
  design = state.kind == review.DESIGN
  reviewer, scratch = await new_reviewer(checks, launch, budget, stop, design)
  async with reviewer:
    # 1. Check.
    outcome = await run_check(reviewer, checks, state, budget, guard, stop_at)
    if not state.findings:
      if state.reported:
        return "no findings"
      if budget.aborted:
        return "the reviewer reported nothing before its token limit"
      return f"the reviewer reported nothing ({outcome})"
    # 2. Correct.
    why = _no_time(stop_at, MIN_ROUND_SEC, "to send the findings back")
    if why:
      return why
    state.phase = review.CORRECT
    count = len(state.findings)
    await state.log(f"sent back: {count} finding{'s' if count != 1 else ''}")
    state.good = await review.keep(checks)  # they pass the gate
    outcome = await author.prompt(
        review.correction_prompt(state.findings, design)
    )
    if not state.answered:
      await state.log("answers: none")
    if outcome != "settled":
      why = await _keep_good(checks, state, "correction")
      return why or f"the author did not finish the correction ({outcome})"
    if not await finish(author, checks, stop_at):
      why = await _keep_good(checks, state, "correction")
      return why or "the files do not pass the gate after the correction"
    state.good = None
    # 3. Back-check, by the same reviewer.
    why = budget.over() or _no_time(
        stop_at, 2 * MIN_ROUND_SEC, "for the back-check"
    )
    if not why and (reviewer.stopped or reviewer.ended):
      why = "the reviewer has stopped"
    if why:
      return why
    state.phase = review.BACK_CHECK
    budget.watch(reviewer, 1.0, "report_backcheck")
    docs = await review.documents(checks)
    await _guarded(
        guard,
        state,
        lambda: reviewer.prompt(
            review.backcheck_prompt(state.findings, docs, design)
        ),
    )
    if not state.backchecked:
      return "the reviewer did not report the back-check"
  agreed = state.still_open(rejected=False)
  disputes = state.still_open(rejected=True)
  await state.log(
      f"still open: {len(agreed)} agreed"
      f"{(': ' + ', '.join(f.id for f in agreed)) if agreed else ''},"
      f" {len(disputes)} disputed"
      f"{(': ' + ', '.join(f.id for f in disputes)) if disputes else ''}"
  )
  if not agreed and not disputes:
    return "every finding dealt with"
  # 4. Tie-breaker, by a fresh conversation.
  if disputes:
    why = budget.over() or _no_time(
        stop_at, 2 * MIN_ROUND_SEC, "for the referee"
    )
    if why:
      await state.log(f"no referee, so the author's answers stand: {why}")
    else:
      state.phase = review.REFEREE
      referee = launch.pi(
          budget.referee,
          review.referee_note(
              checks.workdir,
              scratch,
              apps,
              design,
              launch.file_list(referee=True),
          ),
          REFEREE_TOOLS + (READER_TOOLS if design else ()),
          stop,
      )
      async with referee:
        budget.watch(referee, 1.0, "rule")
        await _guarded(
            guard,
            state,
            lambda: referee.prompt(
                review.referee_prompt(session.instruction, disputes, paths)
            ),
        )
      if not state.ruled:
        await state.log("rulings: none, so the author's answers stand")
  upheld = [f for f in disputes if f.ruling == review.UPHELD]
  if not agreed and not upheld:
    return "nothing left to fix"
  # 5. Last correction.
  why = _no_time(stop_at, MIN_ROUND_SEC, "for the last correction")
  if why:
    return why
  state.phase = review.LAST
  await state.log(
      f"sent back: last correction: {', '.join(f.id for f in agreed + upheld)}"
  )
  state.good = await review.keep(checks)
  outcome = await author.prompt(review.last_prompt(agreed, upheld, design))
  if outcome != "settled":
    why = await _keep_good(checks, state, "last correction")
    return why or f"the author did not finish the last correction ({outcome})"
  if not await finish(author, checks, stop_at):
    why = await _keep_good(checks, state, "last correction")
    if why:
      return why
  state.good = None
  return "after the last correction"


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task and returns the final response.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, lists the workspace, sends the task
  instruction as the first prompt, and runs the deliverable gate when the
  agent stops, then the review when it applies.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir, work = (
        pathlib.Path(scratch) / "agent",
        pathlib.Path(scratch) / "work",
    )
    agent_dir.mkdir()
    work.mkdir()
    scratch_review = pathlib.Path(scratch) / "review"  # the reviewers' cwd
    scratch_review.mkdir()
    scratch_labels = pathlib.Path(scratch) / "labels"  # the helper's cwd
    scratch_labels.mkdir()
    checks = gate.Gate(session)
    state = review.Review(session)
    files = labels.FileList(checks)
    routes = {
        **state.routes(),
        **files.routes(),
        **documents.routes(checks),
        **views.routes(checks),
        **cad.routes(checks),
    }
    async with gate.GateRelay(session, checks, routes) as relay:
      run_for = taskbridge.time_share(session.time_left(), STOP_BEFORE_SEC)
      stop_at = None if run_for is None else time.monotonic() + run_for
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
          # the clock in task-tools.ts
          TASK_START_MS=str(int(time.time() * 1000)),
          TASK_STOP_AT_MS=(
              ""
              if run_for is None
              else str(int((time.time() + run_for) * 1000))
          ),
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )
      await checks.take_baseline()
      has = await installed.describe(session)

      def helper(system_note: str, stop: float | None) -> tuple[Run, Pi]:
        """The file list's helper: the same model, reading only."""
        helper_run = Run(session, model, prefix="labeller: ", final=False)
        argv = pi_argv(
            "label-tools.ts", name, model, system_note, labels.TOOLS
        )
        return helper_run, Pi(
            argv,
            session,
            env=env,
            cwd=str(scratch_labels),
            on_event=helper_run.on_event,
            stop_at=stop,
            log_prefix=helper_run.prefix,
        )

      await files.build(run_for, stop_at, helper)
      argv = pi_argv(
          "task-tools.ts",
          name,
          model,
          note(
              session.workdir,
              # the time left once the file list is built
              None if stop_at is None else _left(stop_at),
              has,
              files.agent_note(),
          ),
      )
      run = Run(session, model)
      async with Pi(
          argv,
          session,
          env=env,
          cwd=str(work),
          on_event=files.watch(run.on_event),
          stop_at=stop_at,
      ) as pi:
        outcome = await pi.prompt(session.instruction)
        if outcome == "settled" and run.replies:
          passed = await finish(pi, checks, stop_at)
          if passed:
            passed = await files.remind(
                pi, stop_at, lambda: finish(pi, checks, stop_at), MIN_ROUND_SEC
            )
          if not REVIEW_ON:
            await state.log("off")
          elif passed:
            launch = Launch(
                session, env, name, model, str(scratch_review), files
            )
            await run_review(pi, run, checks, state, launch, stop_at)
          else:
            await state.log("skipped: the files do not pass the gate")
        elif run.replies:
          await checks.log(f"no check: the first run ended {outcome}")
        await run.report()
  if not run.replies:
    raise RuntimeError(
        f"pi exited with {pi.proc.returncode} before the model answered:"
        f" {chr(10).join(pi.stderr)[-2000:]}"
    )
  return session.final_message or "(pi stopped without a final message)"

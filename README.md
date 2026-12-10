# Agent harness for Physical-Engineering's Last Exam

This is an entry for the [Physical-Engineering's Last Exam](https://www.kaggle.com/competitions/physical-engineerings-last-exam) competition on Kaggle.

The competition gives an AI agent engineering jobs: read the drawings and specifications, do the calculations, and hand in a memo, a schedule or a 3D model. Each job is scored from 0 to 1.

An entry is a harness: the program that sits between a language model and the job. It gives the model its tools, keeps time, and checks the files the model hands in. This harness is the open-source [Pi](https://github.com/badlogic/pi-mono) coding agent (version 1.1.0) with engineering tools and three checks added.

## How it works

```
evaluator ──> serve.py ──> harness.py ──> Pi agent <──> language model
                               │              │
                               │              └── tools ──> task container
                               │
                               └── gate: checks the output files,
                                   sends the agent back up to 3 times
```

1. The evaluator connects and sends one task.
2. The harness starts Pi, which calls the model in a loop. Shell commands and file edits run inside the task's container.
3. When the model stops, the gate checks its output files. If one fails, the model is sent back to fix it.
4. The harness returns the model's final message.

### Tools the model gets

| Tool | What it does |
|---|---|
| `bash`, `read`, `write`, `edit` | Shell and file edits in the task container |
| `read_document` | Returns the text of a PDF, Word, Excel, PowerPoint or email file |
| `view` | Shows a PDF page or an image as a picture, whole or zoomed in on one region |
| `inspect_cad` | Reports what is in a DXF drawing, an IFC model or a FreeCAD file |
| `declare_deliverables` | The model lists the files it will hand in and what each must contain |
| The task's own tools | Any tool servers (MCP) the task provides |

### Checks the harness adds

| Check | What it does |
|---|---|
| Deliverable gate | When the model stops, each declared file must exist, open as its type and contain its listed parts. If not, the model is sent back, up to 3 times. It checks form, not whether the engineering is right. |
| First-version reminder | After 40 tool calls or a quarter of the time with no passing file, the model is told to write a complete first version. |
| Clock | The model sees the time left and gets a warning near the end. The stop 90 seconds before the time limit comes with the organisers' sample harness. |

Two more parts are in the code but switched off in this entry: a reviewer that checks the finished work (`review.py`) and a helper that labels the task's files before the model starts (`labels.py`). Setting `REVIEW=on` or `LABELS=on` under `env:` in `submission.yaml` switches one on.

## Results

One frozen version of this harness ran four models on the competition's 29 public tasks, one attempt per task. The scores and the failure analysis are in [the Kaggle writeup](https://www.kaggle.com/competitions/physical-engineerings-last-exam/writeups/arm).

This commit is set to Gemini 4 Neon in `submission.yaml`, and `artifacts/` holds that run.

## Files

| File | What it is |
|---|---|
| `submission.yaml` | Which model the entry uses, and how to install and start it |
| `serve.py` | Start point: the WebSocket server the evaluator connects to |
| `taskbridge.py` | The competition protocol, unchanged from the organisers' sample |
| `harness.py` | Runs the agent on one task, then the gate |
| `task-tools.ts` | The model's tools, pointed at the task container |
| `gate.py`, `deliverables.py` | The deliverable gate and its file checks |
| `documents.py`, `views.py`, `cad.py` | The code behind `read_document`, `view` and `inspect_cad` |
| `installed.py` | Tells the model which programs and packages the task container has |
| `writes.py` | Logging |
| `review.py`, `review-tools.ts` | The reviewer (off) |
| `labels.py`, `label-tools.ts` | The file-labelling helper (off) |
| `requirements.txt`, `package.json`, `package-lock.json` | Pinned Python packages and Pi 1.1.0 |
| `artifacts/` | What the harness produced on the 29 public tasks: for each task, the output files, the final message and the full trajectory |
| `AGENTS.md` | The competition's instructions for building and checking an entry |
| `LICENSE` | Apache 2.0 |

## Run it

The harness does not run on its own. It runs under the competition's kit, which supplies the tasks, the containers and the grader.

```bash
# from the competition repository
uv run python -m kit check <path-to-this-repo>    # builds the entry and tests that it starts and answers
uv run python eval/run.py <path-to-this-repo>     # runs the 29 public tasks and writes artifacts/
```

A `google-cloud` model needs the kit's local model proxy. See `docs/models.md` in the competition repository.

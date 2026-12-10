// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

/**
 * Routes pi's read, write, edit, and bash tools to the task container through
 * the taskbridge Relay (TASK_RELAY_URL). The tools resolve relative paths and
 * run commands in the task's working directory (TASK_WORKDIR).
 *
 * Also adds the deliverable gate's side inside pi (see gate.py):
 * - a declare_deliverables tool, which records the files the agent must
 *   deliver and returns their checks;
 * - notes on tool results the agent already receives, so they cost no extra
 *   model turn: the time left (TASK_START_MS to TASK_STOP_AT_MS), a warning
 *   before the harness stops the run, and a reminder to write a complete
 *   first version when no declared file passes after a share of the budget.
 *
 * A read_document tool (see documents.py): the harness copies a file out of the
 * task container and returns its text, page by page, with its own packages.
 * A view tool (see views.py): a PDF page or an image as a picture, whole with a
 * labelled grid, or zoomed into one region. An inspect_cad tool (see cad.py):
 * what is in a DXF drawing, an IFC model or a FreeCAD file.
 *
 * And the review's (see review.py), when REVIEW is on: an answer_findings
 * tool, with which the agent answers a reviewer's findings. The reviewer and
 * the referee load review-tools.ts, which reuses the read and bash tools here.
 */
import {Type} from '@earendil-works/pi-ai';
import {
  type ExtensionAPI,
  createBashToolDefinition,
  createEditToolDefinition,
  createReadToolDefinition,
  createWriteToolDefinition,
  defineTool,
} from '@earendil-works/pi-coding-agent';
import {readFile} from 'node:fs/promises';
import http from 'node:http';
import {tmpdir} from 'node:os';
import path from 'node:path';

const RELAY = process.env.TASK_RELAY_URL ?? "";
const WORKDIR = process.env.TASK_WORKDIR ?? "/";
const MAX_EXEC_SEC = 600;
const IMAGES: Record<string, string> = {
	".png": "image/png",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".gif": "image/gif",
	".webp": "image/webp",
};

interface RelayResponse {
	ok?: boolean;
	error?: string;
	truncated?: boolean;
	size?: number;
	content_b64?: string;
	output?: string;
	timed_out?: boolean;
	exit_code: number;
	// gate routes
	text?: string;
	declared?: boolean;
	count?: number;
	passing?: number;
	// view
	image_b64?: string;
	mime?: string;
}

// The clock: when the run started and when the harness stops pi (epoch ms).
const START_MS = Number(process.env.TASK_START_MS) || Date.now();
const STOP_AT_MS = Number(process.env.TASK_STOP_AT_MS) || 0;
// The first-version reminder: after this many tool calls or this share of the
// time, whichever comes first, and again at each multiple while nothing passes.
const REMIND_CALLS = Number(process.env.GATE_REMIND_CALLS) || 40;
const REMIND_SHARE = Number(process.env.GATE_REMIND_SHARE) || 0.25;
const MAX_REMINDERS = 3;
// The review is off unless REVIEW is on, as in harness.py.
const REVIEW_ON = (process.env.REVIEW ?? "off").trim().toLowerCase() !== "off";

/** Posts `body` to a relay route; rejects with the relay's error. */
export function relay(route: string, body: object): Promise<RelayResponse> {
	const url = new URL(`${RELAY}/${route}`);
	const data = Buffer.from(JSON.stringify(body));
	return new Promise((resolve, reject) => {
		const req = http.request(
			{
				hostname: url.hostname,
				port: url.port,
				path: url.pathname,
				method: "POST",
				headers: { "Content-Type": "application/json", "Content-Length": data.length },
			},
			(res) => {
				const chunks: Buffer[] = [];
				res.on("data", (chunk) => chunks.push(chunk));
				res.on("end", () => {
					try {
						const out = JSON.parse(Buffer.concat(chunks).toString() || "{}") as RelayResponse;
						if (res.statusCode !== 200) reject(new Error(out.error ?? `relay answered ${res.statusCode}`));
						else if (out.ok === false) reject(new Error(out.error));
						else resolve(out);
					} catch (err) {
						reject(err);
					}
				});
			},
		);
		req.on("error", reject);
		req.end(data);
	});
}

function quote(s: string): string {
	return `'${s.replace(/'/g, `'\\''`)}'`;
}

/**
 * Wraps `tool` so relative paths (e.g., "../data.csv") resolve and commands
 * start in `workdir`.
 *
 * `pi` uses the cwd of the context passed to a tool (which defaults to pi's own
 * scratch directory), so the tool receives a derived context whose `cwd` is
 * `workdir`. `Object.create` preserves the context's other properties, which pi
 * reads lazily.
 */
// tslint:disable-next-line:no-any
export function inTask(tool: any, workdir: string): any {
	return {
		...tool,
		// tslint:disable-next-line:no-any
		execute: (id: string, params: unknown, signal: unknown, onUpdate: unknown, ctx: any) =>
			tool.execute(id, params, signal, onUpdate, ctx && Object.create(ctx, { cwd: { value: workdir } })),
	};
}

/**
 * Returns a bash call's time limit in seconds: pi's `timeout` when it is a
 * positive number (or numeric string), capped at `max`. Zero, a negative
 * number, or an omitted value returns `max`, since 0 represents "no limit" in
 * pi.
 */
export function execLimit(timeout: unknown, max: number): number {
	const seconds = typeof timeout === "string" && timeout.trim() !== "" ? Number(timeout) : timeout;
	const usable = typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0;
	return usable ? Math.max(1, Math.ceil(Math.min(seconds, max))) : max;
}

/**
 * Formats `exec` output as shown by a bash call, appending a truncation notice
 * at the end when the evaluator cut the middle of the output.
 */
export function execOutput(output: string, truncated: boolean): string {
	const note = "\n[the output was over 100 KB, so its middle was cut; write it to a file and read that in parts]\n";
	return truncated ? output + note : output;
}

/**
 * Returns true if `p` is pi's own temporary log file holding a long command's
 * output (`<tmp>/pi-bash-<16 hex>.log`), which stays local to the harness.
 */
export function isLocalTemp(p: string, tmp: string): boolean {
	return path.dirname(p) === tmp && /^pi-[a-z]+-[0-9a-f]{16}\.log$/.test(path.basename(p));
}

/** Formats a duration for the agent, e.g. "4 h 10 min" or "9 min". */
export function formatLeft(ms: number): string {
	const min = Math.max(0, Math.round(ms / 60000));
	if (min < 60) return `${min} min`;
	const h = Math.floor(min / 60);
	const m = min % 60;
	return m ? `${h} h ${m} min` : `${h} h`;
}

/** The run's clock: when it started and when the harness stops pi (epoch ms). */
export interface Clock {
	start: number;
	stop: number;
}

/** What the notes on tool results have said so far. */
export interface NoteState {
	calls: number;
	lastClockNote: number;
	warned: boolean;
	reminders: number;
	passed: boolean;
}

/** How often the time left is shown: a tenth of the budget, at least 5 min. */
export function clockEvery(c: Clock): number {
	return Math.max(5 * 60000, (c.stop - c.start) / 10);
}

/** How long before the stop the warning comes: a tenth of the budget, 2 to 15 min. */
export function warnBefore(c: Clock): number {
	return Math.min(15 * 60000, Math.max(2 * 60000, (c.stop - c.start) / 10));
}

/**
 * Returns the time notes due on a tool result at `now`, updating `state`: the
 * warning once when the stop is near, else the time left at most every
 * `clockEvery`.
 */
export function clockNotes(state: NoteState, now: number, c: Clock): string[] {
	if (!c.stop || c.stop <= c.start) return [];
	const left = c.stop - now;
	if (!state.warned && left <= warnBefore(c)) {
		state.warned = true;
		state.lastClockNote = now;
		return [
			`[harness] About ${formatLeft(left)} left before the harness stops this run. ` +
				"Make sure every deliverable is complete and saved at its path now, then finish with your summary.",
		];
	}
	if (now - state.lastClockNote >= clockEvery(c)) {
		state.lastClockNote = now;
		return [`[harness] Time left: about ${formatLeft(left)}.`];
	}
	return [];
}

/** Whether a first-version reminder is due: by tool calls or by time, at multiples of each. */
export function reminderDue(state: NoteState, now: number, c: Clock): boolean {
	if (state.passed || state.reminders >= MAX_REMINDERS) return false;
	const k = state.reminders + 1;
	const byCalls = state.calls >= REMIND_CALLS * k;
	const byTime = c.stop > c.start && now - c.start >= REMIND_SHARE * k * (c.stop - c.start);
	return byCalls || byTime;
}

/** The first-version reminder, given the gate's early check. */
export function reminderText(check: RelayResponse, calls: number, elapsedMs: number): string {
	const soFar = `${calls} tool calls and ${formatLeft(elapsedMs)} in`;
	if (!check.declared) {
		return (
			`[harness] ${soFar}, you have not declared your deliverables. Call declare_deliverables with every file ` +
			"the instruction asks for, then write a complete first version of each now, even if rough, and improve it in place."
		);
	}
	return (
		`[harness] ${soFar}, none of your declared deliverables passes the harness checks yet:\n${check.text ?? ""}\n` +
		"Write a complete first version of each now, even if rough, and improve it in place. " +
		"A run that ends without its files scores nothing."
	);
}

/**
 * Registers taskbridge-backed read and bash tools on the pi coding agent
 * extension API, and write and edit when `write` is set, all working in the
 * task's working directory.
 */
export function registerContainerTools(pi: ExtensionAPI, { write }: { write: boolean }) {
	// pi saves a long command's output to a local temp file and points the model at it; reads of that file stay local.
	const isLocal = (p: string) => isLocalTemp(p, tmpdir());

	const readOp = async (p: string) => {
		if (isLocal(p)) return readFile(p);
		const r = await relay("read_file", { path: p });
		if (r.truncated) throw new Error(`${p} is ${r.size} bytes, over the 10 MB a read returns; use bash on it`);
		return Buffer.from(r.content_b64 ?? "", "base64");
	};
	const writeOp = async (p: string, content: string) => {
		await relay("write_file", { path: p, content_b64: Buffer.from(content).toString("base64") });
	};
	// No separate access check: readOp and writeOp report a missing or unwritable file, one round trip fewer.
	const access = async () => {};
	// tslint:disable-next-line:no-any
	const register = (tool: any) => pi.registerTool(inTask(tool, WORKDIR));

	register(
		createReadToolDefinition(WORKDIR, {
			operations: {
				readFile: readOp,
				access,
				detectImageMimeType: async (p) => IMAGES[path.extname(p).toLowerCase()] ?? null,
			},
		}),
	);
	if (write) {
		// The relay's write_file creates missing parent directories.
		register(createWriteToolDefinition(WORKDIR, { operations: { writeFile: writeOp, mkdir: async () => {} } }));
		register(createEditToolDefinition(WORKDIR, { operations: { readFile: readOp, writeFile: writeOp, access } }));
	}
	register(
		createBashToolDefinition(WORKDIR, {
			operations: {
				exec: async (command, cwd, { onData, signal, timeout }) => {
					if (signal?.aborted) throw new Error("aborted");
					const limit = execLimit(timeout, MAX_EXEC_SEC);
					const run = relay("exec", { command: `cd ${quote(cwd)} || exit 1\n${command}`, timeout_sec: limit });
					// The relay cannot cancel an exec: an abort stops the wait, and the command runs on to its time limit.
					const abort = new Promise<never>((_, reject) =>
						signal?.addEventListener("abort", () => reject(new Error("aborted")), { once: true }),
					);
					const r = await Promise.race([run, abort]);
					const output = execOutput(r.output ?? "", Boolean(r.truncated));
					if (output) onData(Buffer.from(output));
					if (r.timed_out) throw new Error(`timeout:${limit}`);
					return { exitCode: r.exit_code };
				},
			},
		}),
	);

	pi.on("before_agent_start", (event) => {
		event.systemPromptOptions.cwd = WORKDIR;
	});
}

/**
 * Registers taskbridge-backed read, write, edit, and bash tools on the pi
 * coding agent extension API, the deliverable gate's tool and notes, and the
 * review's answer_findings tool.
 */
// tslint:disable-next-line:no-default-export
export default function registerTaskTools(pi: ExtensionAPI) {
	registerContainerTools(pi, { write: true });

	// The gate's state inside pi: the clock, and what the notes have said so far.
	const clock: Clock = { start: START_MS, stop: STOP_AT_MS };
	const state: NoteState = { calls: 0, lastClockNote: START_MS, warned: false, reminders: 0, passed: false };
	let checking = false;
	const note = (text: string) => relay("gate/note", { text }).catch(() => undefined);

	pi.registerTool(
		defineTool({
			name: "declare_deliverables",
			label: "Declare deliverables",
			description:
				"Declare every file the instruction asks you to deliver, so the harness can check it. Call it once you " +
				"have read the instruction, before other work, and again whenever the list changes: each call replaces " +
				"the previous list. For each file give its path as the instruction gives it (absolute, or relative to " +
				"the working directory), its type, and its parts: short exact strings it must hold, such as required " +
				"section headings, sheet names, column names or JSON keys, or for a zip the names of the files inside " +
				"it. List only files and parts the instruction asks for; records kept in an app, such as a ticket or a " +
				"wiki page, are not files. The result shows whether each file already " +
				"passes: it exists, is not empty, opens as its type and holds its parts. The checks test that a grader " +
				"can read the file, not that its content is right.",
			promptSnippet: "List the files the instruction asks you to deliver, so the harness can check them",
			parameters: Type.Object({
				deliverables: Type.Array(
					Type.Object({
						path: Type.String({ description: "Where the file must be, as the instruction gives it" }),
						type: Type.String({
							description: "Its type, e.g. docx, xlsx, pdf, zip, csv, json, md, txt, py, ifc or dxf",
						}),
						parts: Type.Optional(
							Type.Array(Type.String(), {
								description:
									"Exact strings it must hold: required headings, sheet or column names, JSON keys, or " +
									"for a zip the names of the files inside it",
							}),
						),
					}),
					{ description: "Every file the instruction asks you to deliver" },
				),
			}),
			async execute(_id, params) {
				const r = await relay("gate/declare", { deliverables: params.deliverables });
				if ((r.passing ?? 0) > 0) state.passed = true;
				return { content: [{ type: "text", text: r.text ?? "Declared." }], details: undefined };
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "read_document",
			label: "Read document",
			description:
				"Read the text of a document in the task's container: a PDF page by page, a Word document, an Excel " +
				"workbook sheet by sheet with row numbers, a PowerPoint deck slide by slide, an email (.eml) or a text " +
				"file. The harness opens the file with its own software, so this works even when the container has no " +
				"PDF or Office tools, and it changes nothing. A call returns up to about 6,000 tokens and says how to " +
				"ask for the rest. To see an image, use read.",
			promptSnippet: "Read a PDF, Word, Excel, PowerPoint or email file's text, page by page",
			parameters: Type.Object({
				path: Type.String({ description: "The file: absolute, or relative to the working directory" }),
				pages: Type.Optional(
					Type.String({
						description:
							'Which pages (PDF), slides, sheets (by number or name) or parts to read, e.g. "3", "2-5", ' +
							'"10-" or "Loads". Default: from the first, as many as fit',
					}),
				),
				rows: Type.Optional(Type.String({ description: 'Excel only: which rows, e.g. "200-400" or "50-"' })),
				formulas: Type.Optional(
					Type.Boolean({ description: "Excel only: show each cell's formula next to its saved value" }),
				),
			}),
			async execute(_id, params) {
				const r = await relay("tools/read", params);
				return { content: [{ type: "text", text: r.text ?? "" }], details: undefined };
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "view",
			label: "View page or image",
			description:
				"Look at a PDF page or an image (PNG, JPEG, TIFF...) in the task's container as a picture: the whole " +
				"page with a labelled grid, or zoomed into one region so small text such as dimensions, notes and " +
				"title blocks can be read. Call it without region first, then zoom in with region. The harness renders " +
				"the file with its own software, so this works in any container, and it changes nothing.",
			promptSnippet: "See a PDF page or a drawing as a picture, and zoom into part of it",
			parameters: Type.Object({
				path: Type.String({ description: "The PDF or image: absolute, or relative to the working directory" }),
				page: Type.Optional(Type.Number({ description: "The PDF page (or TIFF frame), from 1. Default 1" })),
				region: Type.Optional(
					Type.String({
						description:
							'The part to zoom into: a grid cell "C4", a block "C4:E5", a box of fractions from the ' +
							'top-left "0.6,0.7,1,1", or top-left, top-right, bottom-left, bottom-right, center. Default: ' +
							"the whole page with the grid",
					}),
				),
			}),
			async execute(_id, params) {
				const r = await relay("tools/view", params);
				const content: ({ type: "text"; text: string } | { type: "image"; data: string; mimeType: string })[] = [
					{ type: "text", text: r.text ?? "" },
				];
				if (r.image_b64) content.push({ type: "image", data: r.image_b64, mimeType: r.mime ?? "image/png" });
				return { content, details: undefined };
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "inspect_cad",
			label: "Inspect CAD file",
			description:
				"Report what is inside a CAD drawing or building model in the task's container. A DXF drawing: units, " +
				"extents, layers, entity counts, blocks, and every text and dimension with its position; with geometry: " +
				"true, every entity's coordinates. An IFC model: units, site, building and storeys, element counts, and " +
				"each element with its type, storey, material and property sets. A FreeCAD file (.FCStd): each object " +
				"with its properties, spreadsheet cells and sketch dimensions. The harness opens the file with its own " +
				"software, so this works in any container, and it changes nothing. Long reports come in parts.",
			promptSnippet: "Read what is in a DXF drawing, an IFC model or a FreeCAD file",
			parameters: Type.Object({
				path: Type.String({ description: "The file: absolute, or relative to the working directory" }),
				pages: Type.Optional(
					Type.String({ description: 'Which parts of a long report to read, e.g. "2" or "3-". Default: from the first' }),
				),
				layer: Type.Optional(Type.String({ description: "DXF only: show only this layer" })),
				type: Type.Optional(
					Type.String({
						description: 'Show only this kind: a DXF entity type such as "LWPOLYLINE", or an IFC class such as "IfcWall"',
					}),
				),
				geometry: Type.Optional(
					Type.Boolean({ description: "DXF only: list every entity with its coordinates" }),
				),
			}),
			async execute(_id, params) {
				const r = await relay("tools/cad", params);
				return { content: [{ type: "text", text: r.text ?? "" }], details: undefined };
			},
		}),
	);

	if (REVIEW_ON) {
		pi.registerTool(
			defineTool({
				name: "answer_findings",
				label: "Answer review findings",
				description:
					"Only when the harness sends you an independent reviewer's findings: answer each finding by its id, " +
					"once you have fixed it in the file or decided to reject it. Answer fixed or rejected, with a short " +
					"note: what you changed, or why you reject it, with the record or the part of the instruction that " +
					"shows it. Call it once with every finding; a second call replaces the first.",
				promptSnippet: "Answer a reviewer's findings, when the harness sends them",
				parameters: Type.Object({
					answers: Type.Array(
						Type.Object({
							id: Type.String({ description: "The finding's id, e.g. R1" }),
							answer: Type.String({ description: "fixed or rejected" }),
							note: Type.String({
								description: "What you changed, or why you reject it, with the record that shows it",
							}),
						}),
						{ description: "An answer for every finding" },
					),
				}),
				async execute(_id, params) {
					const r = await relay("review/answers", { answers: params.answers });
					return { content: [{ type: "text", text: r.text ?? "Recorded." }], details: undefined };
				},
			}),
		);
	}

	// Notes on tool results: the clock, the warning and the first-version reminder.
	pi.on("tool_result", async (event) => {
		if (event.parentToolCallId) return undefined; // a call made by another tool, not by the model
		state.calls += 1;
		const now = Date.now();
		const warned = state.warned;
		const notes = clockNotes(state, now, clock);
		if (!warned && state.warned) void note(`clock warning sent with ${formatLeft(clock.stop - now)} left`);
		if (!checking && reminderDue(state, now, clock)) {
			checking = true;
			try {
				const check = await relay("gate/check", {
					reason: `${state.calls} tool calls, ${formatLeft(now - clock.start)} in`,
				});
				if (check.declared && (check.passing ?? 0) > 0) {
					state.passed = true;
				} else {
					state.reminders += 1;
					notes.push(reminderText(check, state.calls, now - clock.start));
					void note(`first-version reminder ${state.reminders} sent`);
				}
			} catch {
				state.reminders += 1; // the check failed: do not ask again at once
			} finally {
				checking = false;
			}
		}
		if (!notes.length) return undefined;
		return {
			content: [...event.content, { type: "text" as const, text: `\n${notes.join("\n")}` }],
			structuredContent: event.structuredContent,
		};
	});
}

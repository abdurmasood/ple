/**
 * The tools of the review's other two conversations (see review.py): the
 * reviewer, which checks the finished deliverable, and the referee, which
 * rules on the findings the author disputes.
 *
 * Both work on the task container through the relay, like the first
 * conversation (task-tools.ts), but they only read: they get read and bash,
 * never write or edit, and the harness undoes any change their commands make
 * to the workspace. On a design they also get the first conversation's
 * readers, which change nothing: read_document, view and inspect_cad. Their
 * reports reach the harness through the relay's review routes. The harness
 * enables only the tools a role needs (pi's --tools).
 */
import {Type} from '@earendil-works/pi-ai';
import {type ExtensionAPI, defineTool} from '@earendil-works/pi-coding-agent';

import registerTaskTools, {registerContainerTools, relay} from './task-tools.ts';

/** The first conversation's tools that only read, which a design's review may use. */
export const READERS = new Set(["read_document", "view", "inspect_cad"]);

/**
 * Registers the reader tools of task-tools.ts, and nothing else of it: its
 * other tools, and its notes on tool results, are left out.
 */
export function registerReaders(pi: ExtensionAPI) {
	const only = new Proxy(pi, {
		get(target, key, receiver) {
			// tslint:disable-next-line:no-any
			if (key === "registerTool") return (tool: any) => READERS.has(tool?.name) && target.registerTool(tool);
			if (key === "on") return () => undefined;
			return Reflect.get(target, key, receiver);
		},
	});
	registerTaskTools(only);
}

/**
 * Registers the read and bash tools, and the reviewer's and the referee's
 * report tools.
 */
// tslint:disable-next-line:no-default-export
export default function registerReviewTools(pi: ExtensionAPI) {
	registerContainerTools(pi, { write: false });
	registerReaders(pi);

	// tslint:disable-next-line:no-any
	const report = (name: string, label: string, description: string, route: string, key: string, parameters: any) =>
		pi.registerTool(
			defineTool({
				name,
				label,
				description,
				promptSnippet: label,
				parameters,
				// tslint:disable-next-line:no-any
				async execute(_id: string, params: any) {
					const r = await relay(route, { [key]: params[key] });
					return { content: [{ type: "text", text: r.text ?? "Recorded." }], details: undefined };
				},
			}),
		);

	report(
		"report_findings",
		"Report the review's findings",
		"Report your findings on the deliverable when the request asks for them. Each finding gives the pass that found " +
			"it, where in the file, what is wrong, the evidence, and what the file should say instead. Evidence is a " +
			"record's path in the project folder, or instruction, and what it says, quoted where you can, with its " +
			"page or section. A finding without evidence is dropped. Call it once with every finding, or with an empty " +
			"list if the file holds up; a second call replaces the first.",
		"review/findings",
		"findings",
		Type.Object({
			findings: Type.Array(
				Type.Object({
					pass: Type.String({ description: "The pass: coverage or claims; on a design, rules, sums or format" }),
					where: Type.String({
						description:
							"Where in the file: the section, and the sentence or figure quoted; for a missing answer, where it belongs",
					}),
					problem: Type.String({ description: "What is wrong" }),
					evidence: Type.Array(
						Type.Object({
							source: Type.String({ description: "The record's path in the project folder, or instruction" }),
							says: Type.String({
								description: "What it says, quoted where you can, with its page or section",
							}),
						}),
					),
					fix: Type.Optional(Type.String({ description: "What the file should say or do instead" })),
				}),
				{ description: "Your findings, the most important first" },
			),
		}),
	);

	report(
		"report_backcheck",
		"Report the back-check",
		"Report the back-check of your own findings: for every finding, dealt with or open, and why. Raise nothing " +
			"new. Call it once with every finding; a second call replaces the first.",
		"review/backcheck",
		"results",
		Type.Object({
			results: Type.Array(
				Type.Object({
					id: Type.String({ description: "The finding's id, e.g. R1" }),
					status: Type.String({ description: "dealt with, or open" }),
					reason: Type.String({
						description: "Why; for open, what is still wrong and the record that shows it",
					}),
				}),
				{ description: "A status for every finding" },
			),
		}),
	);

	report(
		"rule",
		"Rule on the disputes",
		"Rule on every disputed finding: upheld, when the file must change, or dismissed, when it stands. Give the " +
			"reason, with the record or the reading of the instruction that decides it, and for upheld exactly what the " +
			"file must say. Call it once with every ruling; a second call replaces the first.",
		"review/rulings",
		"rulings",
		Type.Object({
			rulings: Type.Array(
				Type.Object({
					id: Type.String({ description: "The finding's id, e.g. R1" }),
					ruling: Type.String({ description: "upheld or dismissed" }),
					reason: Type.String({ description: "Why, with the record or reading that decides it" }),
					change: Type.Optional(Type.String({ description: "For upheld: exactly what the file must say" })),
				}),
				{ description: "A ruling for every disputed finding" },
			),
		}),
	);
}

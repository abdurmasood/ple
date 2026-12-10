/**
 * The tools of the file list's helper (see labels.py, issue 3): a separate
 * conversation that reads the project's files before the main work starts and
 * reports what each one is.
 *
 * Like the reviewer (review-tools.ts), it works on the task container through
 * the relay but only reads: it gets read and bash, never write or edit. Its
 * report reaches the harness through the relay's labels/report route. The
 * harness enables only these tools (pi's --tools).
 */
import {Type} from '@earendil-works/pi-ai';
import {type ExtensionAPI, defineTool} from '@earendil-works/pi-coding-agent';

import {registerContainerTools, relay} from './task-tools.ts';

const field = (description: string) => Type.Optional(Type.String({ description }));

/** Registers the read and bash tools, and the helper's report tool. */
// tslint:disable-next-line:no-default-export
export default function registerLabelTools(pi: ExtensionAPI) {
	registerContainerTools(pi, { write: false });

	pi.registerTool(
		defineTool({
			name: "report_labels",
			label: "Report file labels",
			description:
				"Report what some of the project's files are, about ten files a call. Each call adds to what you " +
				"reported; reporting a file again replaces its fields. Never guess: when the file does not say, give " +
				'"not stated"; when only the file name says it, add "(from the file name)".',
			promptSnippet: "Report what some of the project's files are",
			parameters: Type.Object({
				files: Type.Array(
					Type.Object({
						path: Type.String({ description: "The file's path, as the list gives it" }),
						what: field("What it is, in a few words"),
						when: field("Its date"),
						version: field("Its revision or version"),
						project: field("The project, job, site, run or case it belongs to, with its number"),
						made_by: field("Who made it: person or company"),
						replaced: field("Whether a later file replaces it: no, or yes and by which file"),
						flag: field("ok, replaced, other project, draft, or unclear"),
						relevant: field("yes, maybe or no, for the task's question"),
					}),
					{ description: "The files, with what you found" },
				),
			}),
			async execute(_id, params) {
				const r = await relay("labels/report", { files: params.files });
				return { content: [{ type: "text", text: r.text ?? "Recorded." }], details: undefined };
			},
		}),
	);
}

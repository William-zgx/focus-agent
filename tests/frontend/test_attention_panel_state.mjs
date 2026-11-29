import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import vm from "node:vm";

const repoRoot = fileURLToPath(new URL("../..", import.meta.url));
const typescriptModuleUrl = pathToFileURL(
	path.join(repoRoot, "apps/web/node_modules/typescript/lib/typescript.js"),
).href;
const ts = await import(typescriptModuleUrl);

function loadAttentionPanelState() {
	const sourcePath = path.join(
		repoRoot,
		"apps/web/src/features/attention/attention-panel-state.ts",
	);
	const sourceText = readFileSync(sourcePath, "utf8");
	const transpiled = ts.default.transpileModule(sourceText, {
		compilerOptions: {
			module: ts.default.ModuleKind.CommonJS,
			target: ts.default.ScriptTarget.ES2022,
		},
		fileName: sourcePath,
	}).outputText;
	const moduleObj = { exports: {} };
	vm.runInNewContext(transpiled, {
		exports: moduleObj.exports,
		module: moduleObj,
	});
	return moduleObj.exports;
}

function makeSnapshot(overrides = {}) {
	return {
		policy: {
			level: "quiet",
			...(overrides.policy ?? {}),
		},
		resume: {
			goal: "",
			decisions: [],
			open_items: [],
			next_action: null,
			evidence: [],
			...(overrides.resume ?? {}),
		},
		diff: {
			frontier_missing: false,
			new_message_count: 0,
			new_outcome_count: 0,
			new_failed_outcome_count: 0,
			action_transition_count: 0,
			highlights: [],
			...(overrides.diff ?? {}),
		},
		current_cursor: {
			version: 1,
			last_message_id: "msg-1",
			seen_outcome_ids: [],
			action_statuses: {},
			reviewed_at: null,
			...(overrides.current_cursor ?? {}),
		},
	};
}

test("mark reviewed on ask/notify thread does not immediately reopen when diff counts clear", () => {
	const state = loadAttentionPanelState();
	const openItem = {
		kind: "branch_action",
		source_id: "act-1",
		status: "pending",
		text: "Approve branch fork",
	};
	const preReview = makeSnapshot({
		policy: { level: "ask" },
		resume: { open_items: [openItem] },
		diff: {
			frontier_missing: true,
			new_failed_outcome_count: 1,
			action_transition_count: 1,
		},
	});
	const postReview = makeSnapshot({
		policy: { level: "ask" },
		resume: { open_items: [openItem] },
		diff: {
			frontier_missing: false,
			new_failed_outcome_count: 0,
			action_transition_count: 0,
		},
	});

	const dismissedAfterReview = state.capturePostReviewDismissedState(preReview);
	assert.equal(
		state.resolveAttentionPanelOpen(postReview, {
			openOverride: false,
			initialDiff: true,
			dismissedState: dismissedAfterReview,
		}),
		false,
	);

	// Even when collapsing without marking reviewed, counts dropping 1 -> 0 do not reopen.
	const dismissedOnCollapse = state.captureDismissedState(preReview);
	assert.equal(
		state.resolveAttentionPanelOpen(postReview, {
			openOverride: false,
			initialDiff: true,
			dismissedState: dismissedOnCollapse,
		}),
		false,
	);

	// Reconciling lowers the baseline so a later fresh failure reopens the panel.
	const reconciled = state.reconcileDismissedState(
		dismissedOnCollapse,
		postReview,
	);
	assert.equal(reconciled.failedOutcomeCount, 0);
	assert.equal(reconciled.actionTransitionCount, 0);
	assert.equal(reconciled.frontierMissing, false);

	const newFailureSnapshot = makeSnapshot({
		policy: { level: "ask" },
		resume: { open_items: [openItem] },
		diff: { new_failed_outcome_count: 1 },
	});
	assert.equal(
		state.resolveAttentionPanelOpen(newFailureSnapshot, {
			openOverride: false,
			initialDiff: true,
			dismissedState: reconciled,
		}),
		true,
	);
	assert.equal(
		state.resolveAttentionPanelOpen(newFailureSnapshot, {
			openOverride: false,
			initialDiff: true,
			dismissedState: dismissedAfterReview,
		}),
		true,
	);
});

test("dismissed panel reopens on new actionable open items, policy escalation, or frontier loss", () => {
	const state = loadAttentionPanelState();
	const base = makeSnapshot({
		policy: { level: "notify" },
		resume: {
			open_items: [
				{ kind: "interrupt", source_id: "i-1", status: "open", text: "Wait" },
			],
		},
	});
	const dismissed = state.captureDismissedState(base);

	assert.equal(
		state.shouldReopenAfterDismissal(
			makeSnapshot({
				policy: { level: "ask" },
				resume: base.resume,
			}),
			dismissed,
		),
		true,
	);
	assert.equal(
		state.shouldReopenAfterDismissal(
			makeSnapshot({
				policy: { level: "notify" },
				resume: {
					open_items: [
						...base.resume.open_items,
						{
							kind: "branch_action",
							source_id: "a-2",
							status: "pending",
							text: "New action",
						},
					],
				},
			}),
			dismissed,
		),
		true,
	);
	assert.equal(
		state.shouldReopenAfterDismissal(
			makeSnapshot({
				policy: { level: "notify" },
				resume: base.resume,
				diff: { frontier_missing: true },
			}),
			dismissed,
		),
		true,
	);
});

test("computeDefaultOpen handles unlatched stale cache vs latched initialDiff", () => {
	const state = loadAttentionPanelState();
	const quietNoDiff = makeSnapshot({ resume: { goal: "Ship release" } });
	const quietWithDiff = makeSnapshot({
		resume: { goal: "Ship release" },
		diff: { new_message_count: 2 },
	});

	// While initialDiff is unlatched (null), stale cache with no diff stays closed,
	// and fresh arrival with diff auto-opens.
	assert.equal(state.computeDefaultOpen(quietNoDiff, null), false);
	assert.equal(state.computeDefaultOpen(quietWithDiff, null), true);

	// Once latched as false on a settled snapshot, a later quiet diff stays closed.
	assert.equal(state.computeDefaultOpen(quietWithDiff, false), false);
	assert.equal(state.computeDefaultOpen(quietWithDiff, true), true);
});

test("selectVisibleEvidence keeps same-thread action buttons even without threadLinks", () => {
	const state = loadAttentionPanelState();
	const evidence = [
		{ kind: "branch_action", source_id: "s1", thread_id: "t1", action_id: "a1" },
		{ kind: "thread", source_id: "s2", thread_id: "t1", action_id: null },
		{ kind: "thread", source_id: "s3", thread_id: "t2", action_id: null },
	];

	assert.deepEqual(
		state.selectVisibleEvidence(evidence, "t1", false).map((item) => item.source_id),
		["s1"],
	);
	assert.deepEqual(
		state.selectVisibleEvidence(evidence, "t1", true).map((item) => item.source_id),
		["s1", "s3"],
	);
});

test("buildAttentionItemKeys disambiguates repeated fallback IDs and cursor keys detect refreshes", () => {
	const state = loadAttentionPanelState();
	const keys = state.buildAttentionItemKeys([
		{ kind: "message", source_id: "fallback", status: "new" },
		{ kind: "message", source_id: "fallback", status: "new" },
		{ kind: "message", source_id: "fallback", status: "new" },
	]);
	assert.deepEqual(keys, [
		"message:fallback:new",
		"message:fallback:new#2",
		"message:fallback:new#3",
	]);

	const k1 = state.attentionCursorKey({
		version: 1,
		last_message_id: "m1",
		seen_outcome_ids: ["o2", "o1"],
		action_statuses: { b: "open", a: "done" },
		reviewed_at: null,
	});
	const k1Reordered = state.attentionCursorKey({
		version: 1,
		last_message_id: "m1",
		seen_outcome_ids: ["o1", "o2"],
		action_statuses: { a: "done", b: "open" },
		reviewed_at: null,
	});
	const k2 = state.attentionCursorKey({
		version: 1,
		last_message_id: "m2",
		seen_outcome_ids: ["o1", "o2"],
		action_statuses: { a: "done", b: "open" },
		reviewed_at: null,
	});
	assert.equal(k1, k1Reordered);
	assert.notEqual(k1, k2);
});

export type AttentionLevel = "quiet" | "notify" | "ask";

export interface AttentionItemLike {
	source_id: string;
	kind: string;
	status: string;
	text: string;
}

export interface AttentionEvidenceLike {
	source_id: string;
	kind: string;
	thread_id: string;
	action_id?: string | null;
}

export interface AttentionCursorLike {
	version: number;
	last_message_id?: string | null;
	seen_outcome_ids: string[];
	action_statuses: Record<string, string>;
	reviewed_at?: string | null;
}

export interface AttentionSnapshotLike {
	policy: {
		level: AttentionLevel;
	};
	resume: {
		goal: string;
		decisions: AttentionItemLike[];
		open_items: AttentionItemLike[];
		next_action?: AttentionItemLike | null;
		evidence: AttentionEvidenceLike[];
	};
	diff: {
		frontier_missing: boolean;
		new_message_count: number;
		new_outcome_count: number;
		new_failed_outcome_count: number;
		action_transition_count: number;
		highlights: AttentionItemLike[];
	};
	current_cursor: AttentionCursorLike;
}

export interface DismissedAttentionState {
	policyLevel: AttentionLevel;
	failedOutcomeCount: number;
	actionTransitionCount: number;
	frontierMissing: boolean;
	openItemKeys: string[];
}

const ATTENTION_LEVEL_RANK: Record<AttentionLevel, number> = {
	quiet: 0,
	notify: 1,
	ask: 2,
};

function minAttentionLevel(
	left: AttentionLevel,
	right: AttentionLevel,
): AttentionLevel {
	return ATTENTION_LEVEL_RANK[left] <= ATTENTION_LEVEL_RANK[right]
		? left
		: right;
}

export function hasDiff(snapshot: AttentionSnapshotLike): boolean {
	return Boolean(
		snapshot.diff.frontier_missing ||
			snapshot.diff.new_message_count ||
			snapshot.diff.new_outcome_count ||
			snapshot.diff.action_transition_count ||
			snapshot.diff.highlights.length,
	);
}

export function hasResumeValue(snapshot: AttentionSnapshotLike): boolean {
	return Boolean(
		snapshot.resume.goal ||
			snapshot.resume.decisions.length ||
			snapshot.resume.open_items.length ||
			snapshot.resume.next_action,
	);
}

export function shouldDisplayAttention(
	snapshot: AttentionSnapshotLike,
): boolean {
	return Boolean(
		snapshot.policy.level !== "quiet" ||
			hasDiff(snapshot) ||
			hasResumeValue(snapshot),
	);
}

export function computeDefaultOpen(
	snapshot: AttentionSnapshotLike,
	initialDiff: boolean | null,
): boolean {
	const changed = hasDiff(snapshot);
	const effectiveInitialDiff = initialDiff ?? changed;
	return Boolean(
		shouldDisplayAttention(snapshot) &&
			(snapshot.policy.level !== "quiet" ||
				(effectiveInitialDiff && changed) ||
				snapshot.resume.decisions.length ||
				snapshot.resume.open_items.length),
	);
}

export function attentionItemBaseKey(
	item: Pick<AttentionItemLike, "kind" | "source_id" | "status">,
): string {
	return `${item.kind}:${item.source_id}:${item.status}`;
}

export function buildAttentionItemKeys(
	items: ReadonlyArray<
		Pick<AttentionItemLike, "kind" | "source_id" | "status">
	>,
): string[] {
	const seenCounts = new Map<string, number>();
	return items.map((item) => {
		const baseKey = attentionItemBaseKey(item);
		const occurrence = (seenCounts.get(baseKey) ?? 0) + 1;
		seenCounts.set(baseKey, occurrence);
		return occurrence === 1 ? baseKey : `${baseKey}#${occurrence}`;
	});
}

export function buildEvidenceItemKeys(
	evidence: ReadonlyArray<
		Pick<
			AttentionEvidenceLike,
			"kind" | "source_id" | "thread_id" | "action_id"
		>
	>,
): string[] {
	const seenCounts = new Map<string, number>();
	return evidence.map((item) => {
		const baseKey = `${item.kind}:${item.source_id}:${item.thread_id}:${item.action_id ?? ""}`;
		const occurrence = (seenCounts.get(baseKey) ?? 0) + 1;
		seenCounts.set(baseKey, occurrence);
		return occurrence === 1 ? baseKey : `${baseKey}#${occurrence}`;
	});
}

export function attentionCursorKey(
	cursor: AttentionCursorLike | null | undefined,
): string {
	if (!cursor) return "";
	const sortedStatuses = Object.keys(cursor.action_statuses)
		.sort()
		.map((key) => `${key}=${cursor.action_statuses[key]}`);
	return JSON.stringify([
		cursor.version,
		cursor.last_message_id ?? "",
		cursor.reviewed_at ?? "",
		[...cursor.seen_outcome_ids].sort(),
		sortedStatuses,
	]);
}

export function captureDismissedState(
	snapshot: AttentionSnapshotLike,
): DismissedAttentionState {
	return {
		policyLevel: snapshot.policy.level,
		failedOutcomeCount: snapshot.diff.new_failed_outcome_count,
		actionTransitionCount: snapshot.diff.action_transition_count,
		frontierMissing: snapshot.diff.frontier_missing,
		openItemKeys: buildAttentionItemKeys(snapshot.resume.open_items),
	};
}

export function capturePostReviewDismissedState(
	snapshot: AttentionSnapshotLike,
): DismissedAttentionState {
	return {
		policyLevel: snapshot.policy.level,
		failedOutcomeCount: 0,
		actionTransitionCount: 0,
		frontierMissing: false,
		openItemKeys: buildAttentionItemKeys(snapshot.resume.open_items),
	};
}

export function shouldForceOpenAttention(
	snapshot: AttentionSnapshotLike,
): boolean {
	return Boolean(
		snapshot.diff.frontier_missing ||
			snapshot.diff.new_failed_outcome_count > 0 ||
			snapshot.diff.action_transition_count > 0 ||
			snapshot.policy.level !== "quiet",
	);
}

export function shouldReopenAfterDismissal(
	snapshot: AttentionSnapshotLike,
	dismissed: DismissedAttentionState | null,
): boolean {
	if (!shouldForceOpenAttention(snapshot)) {
		return false;
	}
	if (!dismissed) {
		return true;
	}
	if (
		ATTENTION_LEVEL_RANK[snapshot.policy.level] >
		ATTENTION_LEVEL_RANK[dismissed.policyLevel]
	) {
		return true;
	}
	if (snapshot.diff.new_failed_outcome_count > dismissed.failedOutcomeCount) {
		return true;
	}
	if (snapshot.diff.action_transition_count > dismissed.actionTransitionCount) {
		return true;
	}
	if (snapshot.diff.frontier_missing && !dismissed.frontierMissing) {
		return true;
	}
	const dismissedOpenKeys = new Set(dismissed.openItemKeys);
	const currentOpenKeys = buildAttentionItemKeys(snapshot.resume.open_items);
	return currentOpenKeys.some((key) => !dismissedOpenKeys.has(key));
}

/**
 * Lowers a dismissed baseline after diff counts clear or open items resolve, so
 * a subsequent fresh failure or escalation still reopens the panel.
 */
export function reconcileDismissedState(
	dismissed: DismissedAttentionState | null,
	snapshot: AttentionSnapshotLike,
): DismissedAttentionState | null {
	if (!dismissed) return null;
	const nextPolicyLevel = minAttentionLevel(
		dismissed.policyLevel,
		snapshot.policy.level,
	);
	const nextFailedCount = Math.min(
		dismissed.failedOutcomeCount,
		snapshot.diff.new_failed_outcome_count,
	);
	const nextTransitionCount = Math.min(
		dismissed.actionTransitionCount,
		snapshot.diff.action_transition_count,
	);
	const nextFrontierMissing =
		dismissed.frontierMissing && snapshot.diff.frontier_missing;
	const currentOpenKeySet = new Set(
		buildAttentionItemKeys(snapshot.resume.open_items),
	);
	const nextOpenItemKeys = dismissed.openItemKeys.filter((key) =>
		currentOpenKeySet.has(key),
	);
	if (
		nextPolicyLevel === dismissed.policyLevel &&
		nextFailedCount === dismissed.failedOutcomeCount &&
		nextTransitionCount === dismissed.actionTransitionCount &&
		nextFrontierMissing === dismissed.frontierMissing &&
		nextOpenItemKeys.length === dismissed.openItemKeys.length
	) {
		return dismissed;
	}
	return {
		policyLevel: nextPolicyLevel,
		failedOutcomeCount: nextFailedCount,
		actionTransitionCount: nextTransitionCount,
		frontierMissing: nextFrontierMissing,
		openItemKeys: nextOpenItemKeys,
	};
}

export function resolveAttentionPanelOpen(
	snapshot: AttentionSnapshotLike,
	options: {
		openOverride: boolean | null;
		initialDiff: boolean | null;
		dismissedState: DismissedAttentionState | null;
	},
): boolean {
	const defaultOpen = computeDefaultOpen(snapshot, options.initialDiff);
	if (options.openOverride === null) {
		return defaultOpen;
	}
	if (
		options.openOverride === false &&
		shouldReopenAfterDismissal(snapshot, options.dismissedState)
	) {
		return true;
	}
	return options.openOverride;
}

export function filterRemainingOpenItems<T extends AttentionItemLike>(
	openItems: ReadonlyArray<T>,
	nextAction: AttentionItemLike | null | undefined,
): T[] {
	return openItems.filter(
		(item) =>
			!nextAction ||
			item.kind !== nextAction.kind ||
			item.source_id !== nextAction.source_id ||
			item.status !== nextAction.status,
	);
}

export function selectVisibleEvidence<T extends AttentionEvidenceLike>(
	evidence: ReadonlyArray<T>,
	threadId: string,
	hasThreadLinks: boolean,
): T[] {
	return evidence.filter((item) =>
		item.thread_id === threadId ? Boolean(item.action_id) : hasThreadLinks,
	);
}

export function buildDiffMetrics(
	snapshot: AttentionSnapshotLike,
	isChineseUi: boolean,
): string[] {
	return [
		snapshot.diff.new_message_count
			? isChineseUi
				? `${snapshot.diff.new_message_count} 条新消息`
				: `${snapshot.diff.new_message_count} new messages`
			: "",
		snapshot.diff.new_outcome_count
			? isChineseUi
				? `${snapshot.diff.new_outcome_count} 个工具结果`
				: `${snapshot.diff.new_outcome_count} tool outcomes`
			: "",
		snapshot.diff.new_failed_outcome_count
			? isChineseUi
				? `${snapshot.diff.new_failed_outcome_count} 个失败`
				: `${snapshot.diff.new_failed_outcome_count} failed`
			: "",
		snapshot.diff.action_transition_count
			? isChineseUi
				? `${snapshot.diff.action_transition_count} 个状态变化`
				: `${snapshot.diff.action_transition_count} status changes`
			: "",
	].filter(Boolean);
}

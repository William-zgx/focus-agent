import type {
	FocusAgentTrajectoryBatchPromotionPreviewResponse,
	FocusAgentTrajectoryBatchReplayCompareResponse,
	FocusAgentTrajectoryPromotionResponse,
	FocusAgentTrajectoryReplayResponse,
	FocusAgentTrajectoryTurnDetail,
} from "@focus-agent/web-sdk";
import { useEffect, useMemo, useRef, useState } from "react";

import { useFocusAgent } from "@/shared/sdk/focus-agent-provider";
import {
	buildTrajectoryActionRequest,
	type RunningTrajectoryAction,
} from "./trajectory-action-panel-helpers";

export function useTrajectoryActionPanelState({
	batchTurnIds,
	hasBatchSelection,
	selected,
}: {
	batchTurnIds: string[];
	hasBatchSelection: boolean;
	selected: FocusAgentTrajectoryTurnDetail | null;
}) {
	const { client } = useFocusAgent();
	const selectedTurnId = selected?.id ?? "";
	const batchTurnIdsKey = useMemo(
		() => batchTurnIds.join("\n"),
		[batchTurnIds],
	);
	const [caseIdPrefix, setCaseIdPrefix] = useState("traj");
	const [copyToolTrajectory, setCopyToolTrajectory] = useState(true);
	const [copyAnswerSubstring, setCopyAnswerSubstring] = useState(false);
	const [answerSubstringChars, setAnswerSubstringChars] = useState("160");
	const [runningAction, setRunningAction] =
		useState<RunningTrajectoryAction | null>(null);
	const [error, setError] = useState<string | null>(null);
	const [singleResultTurnId, setSingleResultTurnId] = useState(selectedTurnId);
	const [batchResultTurnIdsKey, setBatchResultTurnIdsKey] =
		useState(batchTurnIdsKey);
	const [rawReplayResult, setReplayResult] =
		useState<FocusAgentTrajectoryReplayResponse | null>(null);
	const [rawPromotionResult, setPromotionResult] =
		useState<FocusAgentTrajectoryPromotionResponse | null>(null);
	const [rawBatchReplayResult, setBatchReplayResult] =
		useState<FocusAgentTrajectoryBatchReplayCompareResponse | null>(null);
	const [rawBatchPromotionResult, setBatchPromotionResult] =
		useState<FocusAgentTrajectoryBatchPromotionPreviewResponse | null>(null);
	const [expandedReplayDetails, setExpandedReplayDetails] = useState(false);
	const [expandedPromotionDetails, setExpandedPromotionDetails] =
		useState(false);
	const [expandedBatchDetails, setExpandedBatchDetails] = useState(false);
	const singleRequestEpochRef = useRef(0);
	const batchRequestEpochRef = useRef(0);
	const runningActionRef = useRef<RunningTrajectoryAction | null>(null);

	useEffect(() => {
		return () => {
			singleRequestEpochRef.current += 1;
			batchRequestEpochRef.current += 1;
		};
	}, []);

	useEffect(() => {
		if (singleResultTurnId === selectedTurnId) return;
		singleRequestEpochRef.current += 1;
		if (
			runningActionRef.current === "replay" ||
			runningActionRef.current === "promote"
		) {
			runningActionRef.current = null;
			setRunningAction(null);
		}
		setSingleResultTurnId(selectedTurnId);
		setReplayResult(null);
		setPromotionResult(null);
		setError(null);
		setExpandedReplayDetails(false);
		setExpandedPromotionDetails(false);
	}, [selectedTurnId, singleResultTurnId]);

	useEffect(() => {
		if (batchResultTurnIdsKey === batchTurnIdsKey) return;
		batchRequestEpochRef.current += 1;
		if (
			runningActionRef.current === "batchReplay" ||
			runningActionRef.current === "batchPromote"
		) {
			runningActionRef.current = null;
			setRunningAction(null);
		}
		setBatchResultTurnIdsKey(batchTurnIdsKey);
		setBatchReplayResult(null);
		setBatchPromotionResult(null);
		setExpandedBatchDetails(false);
	}, [batchResultTurnIdsKey, batchTurnIdsKey]);

	const getActionRequest = () =>
		buildTrajectoryActionRequest({
			answerSubstringChars,
			caseIdPrefix,
			copyAnswerSubstring,
			copyToolTrajectory,
		});

	async function handleReplay() {
		if (!selected || runningActionRef.current !== null) return;
		const requestEpoch = ++singleRequestEpochRef.current;
		const targetTurnId = selected.id;
		runningActionRef.current = "replay";
		setRunningAction("replay");
		setError(null);
		try {
			const result = await client.replayTrajectoryTurn(
				targetTurnId,
				getActionRequest(),
			);
			if (singleRequestEpochRef.current !== requestEpoch) return;
			setSingleResultTurnId(targetTurnId);
			setReplayResult(result);
			setExpandedReplayDetails(false);
		} catch (nextError) {
			if (singleRequestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to replay trajectory turn.",
			);
		} finally {
			if (singleRequestEpochRef.current === requestEpoch) {
				runningActionRef.current = null;
				setRunningAction(null);
			}
		}
	}

	async function handlePromote() {
		if (!selected || runningActionRef.current !== null) return;
		const requestEpoch = ++singleRequestEpochRef.current;
		const targetTurnId = selected.id;
		runningActionRef.current = "promote";
		setRunningAction("promote");
		setError(null);
		try {
			const result = await client.promoteTrajectoryTurn(
				targetTurnId,
				getActionRequest(),
			);
			if (singleRequestEpochRef.current !== requestEpoch) return;
			setSingleResultTurnId(targetTurnId);
			setPromotionResult(result);
			setExpandedPromotionDetails(false);
		} catch (nextError) {
			if (singleRequestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to promote trajectory turn.",
			);
		} finally {
			if (singleRequestEpochRef.current === requestEpoch) {
				runningActionRef.current = null;
				setRunningAction(null);
			}
		}
	}

	async function handleBatchReplayCompare() {
		if (!hasBatchSelection || runningActionRef.current !== null) return;
		const requestEpoch = ++batchRequestEpochRef.current;
		const targetBatchKey = batchTurnIdsKey;
		runningActionRef.current = "batchReplay";
		setRunningAction("batchReplay");
		setError(null);
		try {
			const result = await client.batchReplayCompareTrajectoryTurns({
				turn_ids: batchTurnIds,
				...getActionRequest(),
			});
			if (batchRequestEpochRef.current !== requestEpoch) return;
			setBatchResultTurnIdsKey(targetBatchKey);
			setBatchReplayResult(result);
			setBatchPromotionResult(null);
			setExpandedBatchDetails(false);
		} catch (nextError) {
			if (batchRequestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to compare trajectory turns.",
			);
		} finally {
			if (batchRequestEpochRef.current === requestEpoch) {
				runningActionRef.current = null;
				setRunningAction(null);
			}
		}
	}

	async function handleBatchPromotePreview() {
		if (!hasBatchSelection || runningActionRef.current !== null) return;
		const requestEpoch = ++batchRequestEpochRef.current;
		const targetBatchKey = batchTurnIdsKey;
		runningActionRef.current = "batchPromote";
		setRunningAction("batchPromote");
		setError(null);
		try {
			const result = await client.batchPromoteTrajectoryTurnsPreview({
				turn_ids: batchTurnIds,
				...getActionRequest(),
			});
			if (batchRequestEpochRef.current !== requestEpoch) return;
			setBatchResultTurnIdsKey(targetBatchKey);
			setBatchPromotionResult(result);
			setBatchReplayResult(null);
			setExpandedBatchDetails(false);
		} catch (nextError) {
			if (batchRequestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to preview trajectory promotion batch.",
			);
		} finally {
			if (batchRequestEpochRef.current === requestEpoch) {
				runningActionRef.current = null;
				setRunningAction(null);
			}
		}
	}

	const hasCurrentSingleResult = singleResultTurnId === selectedTurnId;
	const hasCurrentBatchResult = batchResultTurnIdsKey === batchTurnIdsKey;

	return {
		answerSubstringChars,
		batchPromotionResult: hasCurrentBatchResult
			? rawBatchPromotionResult
			: null,
		batchReplayResult: hasCurrentBatchResult ? rawBatchReplayResult : null,
		caseIdPrefix,
		copyAnswerSubstring,
		copyToolTrajectory,
		error,
		expandedBatchDetails,
		expandedPromotionDetails,
		expandedReplayDetails,
		handleBatchPromotePreview,
		handleBatchReplayCompare,
		handlePromote,
		handleReplay,
		promotionResult: hasCurrentSingleResult ? rawPromotionResult : null,
		replayResult: hasCurrentSingleResult ? rawReplayResult : null,
		runningAction,
		setAnswerSubstringChars,
		setCaseIdPrefix,
		setCopyAnswerSubstring,
		setCopyToolTrajectory,
		setExpandedBatchDetails,
		setExpandedPromotionDetails,
		setExpandedReplayDetails,
	};
}

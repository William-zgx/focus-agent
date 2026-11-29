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
	const requestEpochRef = useRef(0);

	useEffect(() => {
		return () => {
			requestEpochRef.current += 1;
		};
	}, []);

	useEffect(() => {
		if (singleResultTurnId === selectedTurnId) return;
		requestEpochRef.current += 1;
		setRunningAction(null);
		setSingleResultTurnId(selectedTurnId);
		setReplayResult(null);
		setPromotionResult(null);
		setError(null);
		setExpandedReplayDetails(false);
		setExpandedPromotionDetails(false);
	}, [selectedTurnId, singleResultTurnId]);

	useEffect(() => {
		if (batchResultTurnIdsKey === batchTurnIdsKey) return;
		requestEpochRef.current += 1;
		setRunningAction(null);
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
		if (!selected) return;
		const requestEpoch = ++requestEpochRef.current;
		const targetTurnId = selected.id;
		setRunningAction("replay");
		setError(null);
		try {
			const result = await client.replayTrajectoryTurn(
				targetTurnId,
				getActionRequest(),
			);
			if (requestEpochRef.current !== requestEpoch) return;
			setSingleResultTurnId(targetTurnId);
			setReplayResult(result);
			setExpandedReplayDetails(false);
		} catch (nextError) {
			if (requestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to replay trajectory turn.",
			);
		} finally {
			if (requestEpochRef.current === requestEpoch) {
				setRunningAction(null);
			}
		}
	}

	async function handlePromote() {
		if (!selected) return;
		const requestEpoch = ++requestEpochRef.current;
		const targetTurnId = selected.id;
		setRunningAction("promote");
		setError(null);
		try {
			const result = await client.promoteTrajectoryTurn(
				targetTurnId,
				getActionRequest(),
			);
			if (requestEpochRef.current !== requestEpoch) return;
			setSingleResultTurnId(targetTurnId);
			setPromotionResult(result);
			setExpandedPromotionDetails(false);
		} catch (nextError) {
			if (requestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to promote trajectory turn.",
			);
		} finally {
			if (requestEpochRef.current === requestEpoch) {
				setRunningAction(null);
			}
		}
	}

	async function handleBatchReplayCompare() {
		if (!hasBatchSelection) return;
		const requestEpoch = ++requestEpochRef.current;
		const targetBatchKey = batchTurnIdsKey;
		setRunningAction("batchReplay");
		setError(null);
		try {
			const result = await client.batchReplayCompareTrajectoryTurns({
				turn_ids: batchTurnIds,
				...getActionRequest(),
			});
			if (requestEpochRef.current !== requestEpoch) return;
			setBatchResultTurnIdsKey(targetBatchKey);
			setBatchReplayResult(result);
			setBatchPromotionResult(null);
			setExpandedBatchDetails(false);
		} catch (nextError) {
			if (requestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to compare trajectory turns.",
			);
		} finally {
			if (requestEpochRef.current === requestEpoch) {
				setRunningAction(null);
			}
		}
	}

	async function handleBatchPromotePreview() {
		if (!hasBatchSelection) return;
		const requestEpoch = ++requestEpochRef.current;
		const targetBatchKey = batchTurnIdsKey;
		setRunningAction("batchPromote");
		setError(null);
		try {
			const result = await client.batchPromoteTrajectoryTurnsPreview({
				turn_ids: batchTurnIds,
				...getActionRequest(),
			});
			if (requestEpochRef.current !== requestEpoch) return;
			setBatchResultTurnIdsKey(targetBatchKey);
			setBatchPromotionResult(result);
			setBatchReplayResult(null);
			setExpandedBatchDetails(false);
		} catch (nextError) {
			if (requestEpochRef.current !== requestEpoch) return;
			setError(
				nextError instanceof Error
					? nextError.message
					: "Failed to preview trajectory promotion batch.",
			);
		} finally {
			if (requestEpochRef.current === requestEpoch) {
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

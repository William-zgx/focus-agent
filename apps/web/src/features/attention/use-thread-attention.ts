import type { FocusAgentAttentionCursor } from "@focus-agent/web-sdk";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef } from "react";

import { useThreadState } from "@/features/thread/use-thread-state";
import { queryKeys } from "@/shared/query/query-keys";
import { useFocusAgent } from "@/shared/sdk/focus-agent-provider";

import { attentionCursorKey } from "./attention-panel-state";

export function useThreadAttention(threadId: string) {
	const { client, ready } = useFocusAgent();
	const queryClient = useQueryClient();
	const queryKey = queryKeys.threadAttention(threadId);
	const query = useQuery({
		queryKey,
		queryFn: () => client.getThreadAttention(threadId),
		enabled: ready && Boolean(threadId),
		refetchOnReconnect: false,
	});
	const { data: threadState } = useThreadState(threadId);
	const previousThreadState = useRef<{
		threadId: string;
		value: unknown;
	} | null>(null);
	const refetch = query.refetch;
	const isFetching = query.isFetching;
	const pendingThreadUpdateRef = useRef(false);
	useEffect(() => {
		const previous = previousThreadState.current;
		const hasThreadUpdate = Boolean(
			previous?.threadId === threadId &&
				previous.value &&
				threadState &&
				previous.value !== threadState,
		);
		previousThreadState.current = { threadId, value: threadState };
		if (previous?.threadId !== threadId) {
			pendingThreadUpdateRef.current = false;
			return;
		}
		if (isFetching) {
			if (hasThreadUpdate) pendingThreadUpdateRef.current = true;
			return;
		}
		if (pendingThreadUpdateRef.current || hasThreadUpdate) {
			pendingThreadUpdateRef.current = false;
			void refetch();
		}
	}, [isFetching, refetch, threadId, threadState]);

	const reviewed = useMutation({
		mutationFn: ({
			reviewedThreadId,
			cursor,
		}: {
			reviewedThreadId: string;
			cursor: FocusAgentAttentionCursor;
		}) => client.markThreadAttentionReviewed(reviewedThreadId, { cursor }),
		onSettled: (_cursor, _error, variables) =>
			queryClient.invalidateQueries({
				queryKey: queryKeys.threadAttention(variables.reviewedThreadId),
			}),
	});
	const cursorKey = attentionCursorKey(query.data?.current_cursor);
	const previousCursorRef = useRef<{ threadId: string; key: string } | null>(
		null,
	);
	const resetReview = reviewed.reset;
	useEffect(() => {
		const previous = previousCursorRef.current;
		previousCursorRef.current = { threadId, key: cursorKey };
		if (
			previous?.threadId === threadId &&
			previous.key &&
			cursorKey &&
			previous.key !== cursorKey
		) {
			resetReview();
		}
	}, [cursorKey, resetReview, threadId]);

	const markReviewed = useCallback(
		(cursor: FocusAgentAttentionCursor) =>
			reviewed.mutateAsync({ reviewedThreadId: threadId, cursor }),
		[reviewed.mutateAsync, threadId],
	);
	const isCurrentThreadReview =
		reviewed.variables?.reviewedThreadId === threadId;

	return {
		...query,
		markReviewed,
		reviewError: isCurrentThreadReview ? reviewed.error : null,
		isReviewing: reviewed.isPending && isCurrentThreadReview,
	};
}

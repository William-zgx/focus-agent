import type {
	FocusAgentBranchDecisionDismissRequest,
	FocusAgentBranchDecisionEvent,
} from "@focus-agent/web-sdk";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { queryKeys } from "@/shared/query/query-keys";
import { useFocusAgent } from "@/shared/sdk/focus-agent-provider";

export function useBranchDecisionConfig() {
	const { client, ready } = useFocusAgent();

	return useQuery({
		queryKey: queryKeys.branchDecisionConfig,
		queryFn: () => client.getBranchDecisionConfig(),
		enabled: ready,
	});
}

export function useThreadBranchDecisions(threadId: string) {
	const { client, ready } = useFocusAgent();

	return useQuery({
		queryKey: queryKeys.threadBranchDecisions(threadId),
		queryFn: () => client.listThreadBranchDecisions(threadId, { limit: 20 }),
		enabled: ready && Boolean(threadId),
	});
}

export function useBranchDecisionActions({
	rootThreadId,
	threadId,
}: {
	rootThreadId?: string;
	threadId: string;
}) {
	const { client } = useFocusAgent();
	const queryClient = useQueryClient();

	const refresh = async (
		targetThreadId: string,
		targetRootThreadId?: string,
	) => {
		await Promise.all([
			queryClient.invalidateQueries({
				queryKey: queryKeys.thread(targetThreadId),
			}),
			queryClient.invalidateQueries({
				queryKey: queryKeys.threadBranchDecisions(targetThreadId),
			}),
			targetRootThreadId
				? queryClient.invalidateQueries({
						queryKey: queryKeys.branchTrees,
					})
				: Promise.resolve(),
		]);
	};

	const promote = useMutation({
		onMutate: (decision: FocusAgentBranchDecisionEvent) => ({
			targetThreadId: decision.source_thread_id || threadId,
			targetRootThreadId: decision.root_thread_id || rootThreadId,
		}),
		mutationFn: (decision: FocusAgentBranchDecisionEvent) =>
			client.promoteBranchDecision(
				decision.source_thread_id || threadId,
				decision.decision_id,
			),
		onSuccess: (_data, decision, context) =>
			refresh(
				context?.targetThreadId ?? decision.source_thread_id ?? threadId,
				context?.targetRootThreadId ?? decision.root_thread_id ?? rootThreadId,
			),
	});

	const dismiss = useMutation({
		onMutate: ({
			decision,
		}: {
			decision: FocusAgentBranchDecisionEvent;
			request?: FocusAgentBranchDecisionDismissRequest;
		}) => ({
			targetThreadId: decision.source_thread_id || threadId,
			targetRootThreadId: decision.root_thread_id || rootThreadId,
		}),
		mutationFn: ({
			decision,
			request,
		}: {
			decision: FocusAgentBranchDecisionEvent;
			request?: FocusAgentBranchDecisionDismissRequest;
		}) =>
			client.dismissBranchDecision(
				decision.source_thread_id || threadId,
				decision.decision_id,
				request,
			),
		onSuccess: (_data, { decision }, context) =>
			refresh(
				context?.targetThreadId ?? decision.source_thread_id ?? threadId,
				context?.targetRootThreadId ?? decision.root_thread_id ?? rootThreadId,
			),
	});

	return { dismiss, promote };
}

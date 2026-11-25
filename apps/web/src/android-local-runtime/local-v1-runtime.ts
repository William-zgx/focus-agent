import { handleAgent } from "./agent-runtime";
import { handleAuth, handleConversations } from "./auth-conversation-runtime";
import { errorResponse, jsonResponse } from "./helpers";
import type { LocalFocusAgentRuntime } from "./local-focus-agent-runtime";
import {
	handleMemory,
	handleObservability,
} from "./memory-observability-runtime";
import {
	handleBranchDecisions,
	handleBranches,
	handleThreads,
} from "./thread-branch-routes";

export async function handleLocalV1(
	runtime: LocalFocusAgentRuntime,
	method: string,
	segments: string[],
	searchParams: URLSearchParams,
	init?: RequestInit,
): Promise<Response> {
	const [resource] = segments;
	if (resource === "auth") {
		return handleAuth(runtime, method, segments.slice(1), init);
	}
	if (resource === "models" && method === "GET") {
		return jsonResponse(runtime.modelsResponse());
	}
	if (resource === "branch-decisions") {
		return handleBranchDecisions(runtime, method, segments.slice(1));
	}
	if (resource === "conversations") {
		return handleConversations(runtime, method, segments.slice(1), init);
	}
	if (resource === "threads") {
		return handleThreads(
			runtime,
			method,
			segments.slice(1),
			searchParams,
			init,
		);
	}
	if (resource === "branches") {
		return handleBranches(runtime, method, segments.slice(1), init);
	}
	if (resource === "agent") {
		return handleAgent(runtime, method, segments.slice(1), searchParams, init);
	}
	if (resource === "memory") {
		return handleMemory(runtime, method, segments.slice(1), searchParams, init);
	}
	if (resource === "observability") {
		return handleObservability(
			runtime,
			method,
			segments.slice(1),
			searchParams,
			init,
		);
	}
	if (
		resource === "notes" ||
		resource === "tasks" ||
		resource === "productivity"
	) {
		return errorResponse(
			404,
			"Productivity is disabled in the Android local runtime.",
		);
	}
	if (resource === "admin") {
		return runtime.handleAdmin(method, segments.slice(1), searchParams, init);
	}
	return errorResponse(404, "Unsupported local runtime API route.");
}

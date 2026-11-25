import type {
	FocusAgentConversationListResponse,
	FocusAgentConversationSummary,
	FocusAgentCreateConversationRequest,
	FocusAgentUpdateConversationRequest,
} from "@focus-agent/web-sdk";
import { ANDROID_LOCAL_AUTH_UNSUPPORTED_MESSAGE } from "./constants";
import {
	errorResponse,
	jsonResponse,
	nowIso,
	nullableString,
	parseJsonBody,
	stringValue,
} from "./helpers";
import type { LocalFocusAgentRuntime } from "./local-focus-agent-runtime";
import { newThreadState, principal } from "./state";

export function handleAuth(
	ctx: LocalFocusAgentRuntime,
	method: string,
	segments: string[],
	_init?: RequestInit,
): Response {
	const [resource] = segments;
	if (resource === "me" && method === "GET") {
		return jsonResponse(principal(ctx.currentUser()));
	}
	if (
		[
			"change-password",
			"demo-token",
			"login",
			"logout",
			"refresh",
			"register",
			"sessions",
		].includes(resource)
	) {
		return errorResponse(403, ANDROID_LOCAL_AUTH_UNSUPPORTED_MESSAGE);
	}
	return errorResponse(404, "Unsupported local auth route.");
}

export function handleConversations(
	ctx: LocalFocusAgentRuntime,
	method: string,
	segments: string[],
	init?: RequestInit,
): Response {
	const [rootThreadId, action] = segments;
	if (!rootThreadId && method === "GET") {
		return jsonResponse({
			conversations: ctx.state.conversations,
		} satisfies FocusAgentConversationListResponse);
	}
	if (!rootThreadId && method === "POST") {
		const body = parseJsonBody(init) as FocusAgentCreateConversationRequest;
		const timestamp = nowIso();
		const threadId = ctx.nextId("thread", "local-thread");
		const title = nullableString(body.title) ?? "New local chat";
		ctx.state.threads[threadId] = newThreadState(threadId, threadId);
		const conversation: FocusAgentConversationSummary = {
			root_thread_id: threadId,
			title,
			is_archived: false,
			archived_at: null,
			created_at: timestamp,
			updated_at: timestamp,
		};
		ctx.state.conversations.unshift(conversation);
		ctx.persist();
		return jsonResponse(conversation);
	}
	const conversation = ctx.state.conversations.find(
		(item) => item.root_thread_id === rootThreadId,
	);
	if (!conversation) return errorResponse(404, "Conversation not found.");
	if (!action && method === "PATCH") {
		const body = parseJsonBody(init) as FocusAgentUpdateConversationRequest;
		conversation.title = stringValue(body.title).trim() || conversation.title;
		conversation.updated_at = nowIso();
		ctx.persist();
		return jsonResponse(conversation);
	}
	if (action === "archive" && method === "POST") {
		conversation.is_archived = true;
		conversation.archived_at = nowIso();
		conversation.updated_at = nowIso();
		ctx.persist();
		return jsonResponse(conversation);
	}
	if (action === "activate" && method === "POST") {
		conversation.is_archived = false;
		conversation.archived_at = null;
		conversation.updated_at = nowIso();
		ctx.persist();
		return jsonResponse(conversation);
	}
	return errorResponse(404, "Unsupported local conversation route.");
}

export function touchConversation(
	ctx: LocalFocusAgentRuntime,
	rootThreadId: string,
	message: string,
): void {
	const conversation = ctx.state.conversations.find(
		(item) => item.root_thread_id === rootThreadId,
	);
	if (!conversation) return;
	conversation.updated_at = nowIso();
	if (
		message.trim() &&
		(!conversation.title || conversation.title === "New local chat")
	) {
		conversation.title = message.trim().slice(0, 48);
	}
}

import type {
	BranchTreeNode,
	BranchTreeResponse,
	FocusAgentAdminConfig,
	FocusAgentApplyMergeDecisionRequest,
	FocusAgentApplyMergeDecisionResponse,
	FocusAgentBranchActionProposal,
	FocusAgentBranchDecisionConfig,
	FocusAgentBranchDecisionEvent,
	FocusAgentBranchRecord,
	FocusAgentForkBranchRequest,
	FocusAgentHarnessRunRequest,
	FocusAgentMergeProposal,
	FocusAgentModelsResponse,
	FocusAgentUser,
	ThreadResolution,
	ThreadStateResponse,
} from "@focus-agent/web-sdk";
import { handleAdminConfig } from "./admin-runtime";
import {
	localCapabilities,
	localContextEvidenceRecord,
	localEnabledTools,
	localSelectedSkills,
	localSkillCatalogItems,
	localTool,
	localToolEnabled,
} from "./agent-runtime";
import {
	applyMergeDecision,
	branchDecisionConfig,
	branchTree,
	branchTreeNode,
	createBranchActionFromDecision,
	forkBranchRecord,
	localBranchDecisions,
	prepareMergeProposal,
	recordLocalBranchDecision,
	setLocalBranchDecisions,
	threadResolution,
	updateBranchDecisionSummary,
	updateLocalBranchDecision,
} from "./branch-logic";
import {
	ANDROID_LOCAL_ADMIN_UNSUPPORTED_MESSAGE,
	ANDROID_LOCAL_AUTH_UNSUPPORTED_MESSAGE,
	LOCAL_TENANT_ID,
	LOCAL_USER_ID,
	STORAGE_KEY,
} from "./constants";
import { errorResponse, id, nowIso, routeSegments } from "./helpers";
import { LocalRunCancellationRegistry } from "./local-run-cancellation";
import { executeLocalAppTool } from "./local-tool-execution";
import { localAppToolPlan } from "./local-tool-planning";
import { handleLocalV1 } from "./local-v1-runtime";
import {
	readSecureModelSecrets,
	writeSecureModelSecrets,
} from "./model-provider";
import {
	adminConfigResponse,
	modelProvider,
	modelProviderLabel,
	modelsResponse,
	providerConfigForModel,
} from "./model-runtime";
import { initialState, localUser, normalizeStoredState } from "./state";
import { handleV2, streamRun } from "./stream-runtime";
import type {
	JsonRecord,
	LocalRuntimeSequence,
	LocalRuntimeState,
	LocalToolExecution,
	ResolvedLocalModelProvider,
} from "./types";

export function createLocalFocusAgentFetch(): typeof fetch {
	const runtime = new LocalFocusAgentRuntime();
	return ((input, init) => runtime.fetch(input, init)) as typeof fetch;
}

export class LocalFocusAgentRuntime {
	modelSecrets: Record<string, { apiKey?: string }> = {};
	readonly runCancellations = new LocalRunCancellationRegistry();
	secretsReady: Promise<void> | null = null;
	state = this.loadState();

	constructor(
		private readonly modelSecretStorage: {
			read(): Promise<Record<string, { apiKey?: string }>>;
			write(secrets: Record<string, { apiKey?: string }>): Promise<void>;
		} = {
			read: readSecureModelSecrets,
			write: writeSecureModelSecrets,
		},
	) {}

	async fetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
		if (init?.signal?.aborted) {
			throw init.signal.reason ?? new DOMException("Aborted", "AbortError");
		}
		const requestUrl =
			input instanceof Request
				? input.url
				: input instanceof URL
					? input.href
					: input;
		const url = new URL(requestUrl, window.location.origin);
		const method = (
			init?.method ?? (input instanceof Request ? input.method : "GET")
		).toUpperCase();
		const segments = routeSegments(url.pathname);
		const headers = new Headers(
			input instanceof Request ? input.headers : undefined,
		);
		if (init?.headers) {
			for (const [name, value] of new Headers(init.headers)) {
				headers.set(name, value);
			}
		}
		if (headers.get("Authorization")?.trim()) {
			return errorResponse(401, ANDROID_LOCAL_AUTH_UNSUPPORTED_MESSAGE);
		}
		await this.ensureSecrets();

		if (segments[0] === "v1") {
			return handleLocalV1(
				this,
				method,
				segments.slice(1),
				url.searchParams,
				init,
			);
		}
		if (segments[0] === "v2") {
			return handleV2(this, method, segments.slice(1), init);
		}
		return errorResponse(404, "Unsupported local runtime endpoint.");
	}

	loadState(): LocalRuntimeState {
		try {
			const raw = window.localStorage.getItem(STORAGE_KEY);
			if (!raw) return initialState();
			const parsed = JSON.parse(raw) as LocalRuntimeState;
			if (
				(parsed?.version !== 1 && parsed?.version !== 2) ||
				!parsed.threads ||
				!parsed.conversations
			) {
				return initialState();
			}
			const state = normalizeStoredState(parsed);
			window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
			return state;
		} catch {
			return initialState();
		}
	}

	persist(): void {
		try {
			this.writeStateToLocalStorage();
		} catch (error) {
			console.warn("Failed to persist Android local runtime state", error);
		}
	}

	private writeStateToLocalStorage(): void {
		const { modelSecrets: legacyModelSecrets, ...stateWithoutSecrets } =
			this.state;
		const persistedState = legacyModelSecrets
			? { ...stateWithoutSecrets, modelSecrets: legacyModelSecrets }
			: stateWithoutSecrets;
		window.localStorage.setItem(STORAGE_KEY, JSON.stringify(persistedState));
	}

	async ensureSecrets(): Promise<void> {
		const activeAttempt = this.secretsReady ?? this.loadSecrets();
		this.secretsReady = activeAttempt;
		try {
			await activeAttempt;
		} catch (error) {
			if (this.secretsReady === activeAttempt) {
				this.secretsReady = null;
			}
			throw error;
		}
	}

	async loadSecrets(): Promise<void> {
		const storedSecrets = await this.modelSecretStorage.read();
		const legacySecrets = this.state.modelSecrets ?? {};
		this.modelSecrets = { ...legacySecrets, ...storedSecrets };
		if (this.state.modelSecrets) {
			const legacyModelSecrets = this.state.modelSecrets;
			await this.persistSecrets();
			delete this.state.modelSecrets;
			try {
				this.writeStateToLocalStorage();
			} catch (error) {
				this.state.modelSecrets = legacyModelSecrets;
				throw error;
			}
		}
	}

	async persistSecrets(): Promise<void> {
		await this.modelSecretStorage.write(this.modelSecrets);
	}

	nextId(prefix: keyof LocalRuntimeSequence, label: string): string {
		const value = this.state.sequence[prefix];
		this.state.sequence[prefix] += 1;
		return id(label, value);
	}

	currentUser(): FocusAgentUser {
		let user = this.state.users.find((item) => item.user_id === LOCAL_USER_ID);
		if (!user) {
			user = localUser();
			this.state.users.unshift(user);
			this.persist();
		}
		user.last_seen_at = nowIso();
		return user;
	}

	addAuditEvent(
		action: string,
		resourceType: string,
		resourceId?: string | null,
		metadata: JsonRecord = {},
	): void {
		this.state.auditEvents.unshift({
			event_id: this.nextId("audit", "local-audit"),
			actor_user_id: LOCAL_USER_ID,
			tenant_id: LOCAL_TENANT_ID,
			action,
			resource_type: resourceType,
			resource_id: resourceId ?? null,
			decision: "allowed",
			reason: "android-local-runtime",
			metadata,
			request_id: null,
			created_at: nowIso(),
		});
	}

	localTool(name: string) {
		return localTool(this, name);
	}

	localEnabledTools() {
		return localEnabledTools(this);
	}

	localToolEnabled(name: string): boolean {
		return localToolEnabled(this, name);
	}

	localCapabilities() {
		return localCapabilities(this);
	}

	localSkillCatalogItems() {
		return localSkillCatalogItems(this);
	}

	localSelectedSkills(message: string, hints: string[] = []) {
		return localSelectedSkills(this, message, hints);
	}

	localContextEvidenceRecord(
		input: { message?: unknown; thread_id?: unknown; turn_id?: unknown } = {},
	) {
		return localContextEvidenceRecord(this, input);
	}

	adminConfigResponse(): FocusAgentAdminConfig {
		return adminConfigResponse(this);
	}

	providerConfigForModel(selectedModel: string): {
		model: string;
		provider: FocusAgentAdminConfig["models"]["providers"][number] | null;
	} | null {
		return providerConfigForModel(this, selectedModel);
	}

	modelProvider(selectedModel: string): ResolvedLocalModelProvider | null {
		return modelProvider(this, selectedModel);
	}

	modelProviderLabel(selectedModel: string): string {
		return modelProviderLabel(this, selectedModel);
	}

	localAppToolPlan(
		thread: ThreadStateResponse,
		message: string,
	): Array<{ name: string; args: Record<string, unknown> }> {
		return localAppToolPlan(this, thread, message);
	}

	executeLocalAppTool(
		thread: ThreadStateResponse,
		name: string,
		args: Record<string, unknown>,
	): LocalToolExecution {
		return executeLocalAppTool(this, thread, name, args);
	}

	async handleAdmin(
		method: string,
		segments: string[],
		_searchParams: URLSearchParams,
		init?: RequestInit,
	): Promise<Response> {
		if (segments[0] === "config") {
			return this.handleAdminConfig(method, segments[1], init);
		}
		return errorResponse(403, ANDROID_LOCAL_ADMIN_UNSUPPORTED_MESSAGE);
	}

	async handleAdminConfig(
		method: string,
		resource?: string,
		init?: RequestInit,
	): Promise<Response> {
		return handleAdminConfig(this, method, resource, init);
	}

	streamRun(
		threadId: string,
		request: FocusAgentHarnessRunRequest,
		signal?: AbortSignal,
	): Response {
		return streamRun(this, threadId, request, signal);
	}

	modelsResponse(): FocusAgentModelsResponse {
		return modelsResponse(this);
	}

	threadResolution(thread: ThreadStateResponse): ThreadResolution {
		return threadResolution(this, thread);
	}

	branchDecisionConfig(): FocusAgentBranchDecisionConfig {
		return branchDecisionConfig(this);
	}

	localBranchDecisions(threadId: string): FocusAgentBranchDecisionEvent[] {
		return localBranchDecisions(this, threadId);
	}

	setLocalBranchDecisions(
		threadId: string,
		decisions: FocusAgentBranchDecisionEvent[],
	): void {
		setLocalBranchDecisions(this, threadId, decisions);
	}

	updateBranchDecisionSummary(thread: ThreadStateResponse): void {
		updateBranchDecisionSummary(this, thread);
	}

	updateLocalBranchDecision(
		thread: ThreadStateResponse,
		decisionId: string,
		status: "promoted" | "dismissed",
		dismissReason: string | null,
	): FocusAgentBranchDecisionEvent | null {
		return updateLocalBranchDecision(
			this,
			thread,
			decisionId,
			status,
			dismissReason,
		);
	}

	createBranchActionFromDecision(
		thread: ThreadStateResponse,
		decision: FocusAgentBranchDecisionEvent,
		timestamp: string,
	): FocusAgentBranchActionProposal | null {
		return createBranchActionFromDecision(this, thread, decision, timestamp);
	}

	recordLocalBranchDecision(
		thread: ThreadStateResponse,
		message: string,
		runId: string,
	): FocusAgentBranchDecisionEvent | null {
		return recordLocalBranchDecision(this, thread, message, runId);
	}

	branchTree(rootThreadId: string): BranchTreeResponse {
		return branchTree(this, rootThreadId);
	}

	branchTreeNode(thread: ThreadStateResponse): BranchTreeNode {
		return branchTreeNode(this, thread);
	}

	forkBranchRecord(
		request: FocusAgentForkBranchRequest,
	): FocusAgentBranchRecord | null {
		return forkBranchRecord(this, request);
	}

	prepareMergeProposal(thread: ThreadStateResponse): FocusAgentMergeProposal {
		return prepareMergeProposal(this, thread);
	}

	applyMergeDecision(
		thread: ThreadStateResponse,
		request: FocusAgentApplyMergeDecisionRequest,
	): FocusAgentApplyMergeDecisionResponse {
		return applyMergeDecision(this, thread, request);
	}
}

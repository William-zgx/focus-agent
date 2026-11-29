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

function loadAdminConfigDraftUtils() {
	const sourcePath = path.join(
		repoRoot,
		"apps/web/src/pages/admin/admin-config-draft-utils.ts",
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

function makeAdminConfig() {
	return {
		models: {
			source: { exists: true, path: "models.yaml", writable: true },
			default_model: "openai:gpt-5",
			helper_model: "openai:gpt-5-mini",
			model_choices: ["openai:gpt-5"],
			requires_restart: false,
			providers: [
				{
					id: "openai",
					label: "OpenAI",
					backend_provider: "openai-compatible",
					aliases: ["oai"],
					logo_slug: "openai",
					logo_letter: "O",
					base_url_env: "OPENAI_BASE_URL",
					base_url_default: "https://api.openai.com/v1",
					base_url_configured: true,
					api_key_env: "OPENAI_API_KEY",
					api_key_configured: true,
				},
				{
					id: "deepseek",
					label: "DeepSeek",
					backend_provider: "openai-compatible",
					aliases: [],
					logo_slug: null,
					logo_letter: "D",
					base_url_env: null,
					base_url_default: "https://api.deepseek.com",
					base_url_configured: true,
					api_key_env: null,
					api_key_configured: false,
				},
			],
			models: [
				{
					id: "openai:gpt-5",
					label: "GPT-5",
					protocol: "chat",
					supports_thinking: true,
					default_thinking_enabled: false,
					request_kwargs: {},
					thinking_enabled_request_kwargs: {},
					thinking_disabled_request_kwargs: {},
					thinking_disabled_model_name: null,
					reasoning_effort: "medium",
					no_temperature: false,
					thinking_enable_extra_body_type: null,
					thinking_disable_extra_body_type: null,
					thinking_disable_switch_model: null,
				},
				{
					id: "deepseek:reasoner",
					label: "Reasoner",
					protocol: "chat",
					supports_thinking: true,
					default_thinking_enabled: true,
					request_kwargs: {},
					thinking_enabled_request_kwargs: {},
					thinking_disabled_request_kwargs: {},
					thinking_disabled_model_name: null,
					reasoning_effort: null,
					no_temperature: true,
					thinking_enable_extra_body_type: null,
					thinking_disable_extra_body_type: null,
					thinking_disable_switch_model: null,
				},
			],
		},
		tools: {
			source: { exists: true, path: "tools.yaml", writable: true },
			requires_restart: false,
			tools: [
				{
					name: "web_search",
					label: "Web Search",
					description: "Search the web",
					enabled: true,
					settings: {},
					metadata: {},
				},
			],
			providers: [
				{
					id: "duckduckgo",
					enabled: true,
					order: 1,
					overrides: ["web_search"],
					metadata: { mode: "html" },
				},
				{
					id: "tavily",
					enabled: false,
					order: 2,
					overrides: [],
					metadata: {},
				},
			],
		},
		skills: { catalog: [], enabled: true },
		policies: { items: [] },
		system: { items: [] },
	};
}

test("admin config provider and model drafts keep stable draftKey across ID edits", () => {
	const utils = loadAdminConfigDraftUtils();
	const config = makeAdminConfig();

	const modelDraft = utils.buildModelDraft(config);
	assert.equal(modelDraft.providers.length, 2);
	assert.equal(modelDraft.models.length, 2);
	assert.ok(modelDraft.providers[0].draftKey);
	assert.ok(modelDraft.providers[1].draftKey);
	assert.notEqual(
		modelDraft.providers[0].draftKey,
		modelDraft.providers[1].draftKey,
	);
	assert.ok(modelDraft.models[0].draftKey);
	assert.ok(modelDraft.models[1].draftKey);
	assert.notEqual(modelDraft.models[0].draftKey, modelDraft.models[1].draftKey);

	const originalProviderKey = modelDraft.providers[0].draftKey;
	const originalModelKey = modelDraft.models[0].draftKey;

	const editedProviderDraft = {
		...modelDraft,
		providers: modelDraft.providers.map((provider, index) =>
			index === 0 ? { ...provider, id: "openai-enterprise" } : provider,
		),
	};
	assert.equal(editedProviderDraft.providers[0].id, "openai-enterprise");
	assert.equal(editedProviderDraft.providers[0].draftKey, originalProviderKey);

	const editedModelDraft = utils.updateModelEntryDraft(editedProviderDraft, 0, {
		id: "openai-enterprise:gpt-5",
	});
	assert.equal(editedModelDraft.models[0].id, "openai-enterprise:gpt-5");
	assert.equal(editedModelDraft.models[0].draftKey, originalModelKey);

	const addedProviderA = utils.emptyModelProviderDraft();
	const addedProviderB = utils.emptyModelProviderDraft();
	assert.ok(addedProviderA.draftKey);
	assert.ok(addedProviderB.draftKey);
	assert.notEqual(addedProviderA.draftKey, addedProviderB.draftKey);

	const toolDraft = utils.buildToolDraft(config);
	assert.equal(toolDraft.providers.length, 2);
	assert.ok(toolDraft.providers[0].draftKey);
	assert.ok(toolDraft.providers[1].draftKey);
	assert.notEqual(
		toolDraft.providers[0].draftKey,
		toolDraft.providers[1].draftKey,
	);
	const originalToolProviderKey = toolDraft.providers[0].draftKey;
	const editedToolDraft = {
		...toolDraft,
		providers: toolDraft.providers.map((provider, index) =>
			index === 0 ? { ...provider, id: "ddg-custom" } : provider,
		),
	};
	assert.equal(editedToolDraft.providers[0].id, "ddg-custom");
	assert.equal(editedToolDraft.providers[0].draftKey, originalToolProviderKey);

	const addedToolProviderA = utils.emptyToolProviderDraft();
	const addedToolProviderB = utils.emptyToolProviderDraft();
	assert.ok(addedToolProviderA.draftKey);
	assert.ok(addedToolProviderB.draftKey);
	assert.notEqual(addedToolProviderA.draftKey, addedToolProviderB.draftKey);
});

test("admin config save payload serialization strips client-only draftKey fields", () => {
	const utils = loadAdminConfigDraftUtils();
	const config = makeAdminConfig();

	const modelDraft = utils.updateModelEntryDraft(
		utils.buildModelDraft(config),
		0,
		{ id: "openai:gpt-5-renamed" },
	);
	modelDraft.providers[0] = {
		...modelDraft.providers[0],
		id: "openai-renamed",
	};
	const modelPayload = utils.modelDraftToRequest(modelDraft, false);
	assert.equal(modelPayload.providers[0].id, "openai-renamed");
	assert.equal(modelPayload.models[0].id, "openai:gpt-5-renamed");
	for (const provider of modelPayload.providers) {
		assert.equal("draftKey" in provider, false);
	}
	for (const model of modelPayload.models) {
		assert.equal("draftKey" in model, false);
	}

	const toolDraft = utils.buildToolDraft(config);
	toolDraft.providers[0] = {
		...toolDraft.providers[0],
		id: "duckduckgo-renamed",
	};
	const toolPayload = utils.toolDraftToRequest(toolDraft, false);
	assert.equal(toolPayload.providers[0].id, "duckduckgo-renamed");
	for (const provider of toolPayload.providers) {
		assert.equal("draftKey" in provider, false);
	}
});

test("admin config panels key editable provider and model cards by stable draftKey", () => {
	const modelPanelSource = readFileSync(
		path.join(
			repoRoot,
			"apps/web/src/pages/admin/admin-config-model-panel.tsx",
		),
		"utf8",
	);
	const toolPanelSource = readFileSync(
		path.join(
			repoRoot,
			"apps/web/src/pages/admin/admin-config-tool-policy-panels.tsx",
		),
		"utf8",
	);

	assert.equal(modelPanelSource.includes("key={provider.draftKey}"), true);
	assert.equal(modelPanelSource.includes("key={model.draftKey}"), true);
	assert.equal(modelPanelSource.includes("${provider.id}-${index}"), false);
	assert.equal(modelPanelSource.includes("${model.id}-${index}"), false);

	assert.equal(toolPanelSource.includes("key={provider.draftKey}"), true);
	assert.equal(toolPanelSource.includes("${provider.id}-${index}"), false);
});

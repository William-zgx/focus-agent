import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath, pathToFileURL } from "node:url";

const repoRoot = fileURLToPath(new URL("../..", import.meta.url));
const typescriptModuleUrl = pathToFileURL(
  path.join(repoRoot, "apps/web/node_modules/typescript/lib/typescript.js"),
).href;
const ts = (await import(typescriptModuleUrl)).default;

function transpile(sourceText, fileName = "regression.ts") {
  return ts.transpileModule(sourceText, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
    fileName,
  }).outputText;
}

function loadModule(relativePath, requireStub) {
  const sourcePath = path.join(repoRoot, relativePath);
  const moduleObject = { exports: {} };
  vm.runInNewContext(transpile(readFileSync(sourcePath, "utf8"), sourcePath), {
    exports: moduleObject.exports,
    module: moduleObject,
    require: requireStub,
  });
  return moduleObject.exports;
}

function dependenciesChanged(previous, next) {
  return (
    !previous ||
    !next ||
    previous.length !== next.length ||
    previous.some((value, index) => !Object.is(value, next[index]))
  );
}

function createHookRuntime() {
  const slots = [];
  let cursor = 0;
  let currentProps;
  let hook;
  let output;
  let pendingEffects = [];
  let renderRequested = false;

  const react = {
    useCallback(callback, dependencies) {
      return react.useMemo(() => callback, dependencies);
    },
    useEffect(effect, dependencies) {
      const index = cursor++;
      const previous = slots[index];
      slots[index] = {
        cleanup: previous?.cleanup,
        dependencies,
      };
      if (dependenciesChanged(previous?.dependencies, dependencies)) {
        pendingEffects.push({ effect, index });
      }
    },
    useMemo(factory, dependencies) {
      const index = cursor++;
      const previous = slots[index];
      if (!previous || dependenciesChanged(previous.dependencies, dependencies)) {
        slots[index] = { dependencies, value: factory() };
      }
      return slots[index].value;
    },
    useRef(initialValue) {
      const index = cursor++;
      if (!slots[index]) slots[index] = { current: initialValue };
      return slots[index];
    },
    useState(initialValue) {
      const index = cursor++;
      if (!slots[index]) {
        slots[index] = {
          value:
            typeof initialValue === "function" ? initialValue() : initialValue,
        };
      }
      const setValue = (nextValue) => {
        const previousValue = slots[index].value;
        const value =
          typeof nextValue === "function"
            ? nextValue(previousValue)
            : nextValue;
        if (!Object.is(previousValue, value)) {
          slots[index].value = value;
          renderRequested = true;
        }
      };
      return [slots[index].value, setValue];
    },
  };

  function render(props = currentProps) {
    currentProps = props;
    let renders = 0;
    do {
      renders += 1;
      if (renders > 100) throw new Error("Hook render did not settle");
      cursor = 0;
      pendingEffects = [];
      renderRequested = false;
      output = hook(currentProps);
      const effects = pendingEffects;
      for (const { effect, index } of effects) {
        if (typeof slots[index].cleanup === "function") {
          slots[index].cleanup();
        }
        slots[index].cleanup = effect();
      }
    } while (renderRequested);
    return output;
  }

  return {
    react,
    initialize(nextHook, props) {
      hook = nextHook;
      return render(props);
    },
    flush() {
      return renderRequested ? render() : output;
    },
    get output() {
      return output;
    },
    render,
    unmount() {
      for (const slot of slots) {
        if (typeof slot?.cleanup === "function") slot.cleanup();
      }
    },
  };
}

function createDeferred() {
  let reject;
  let resolve;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    reject = rejectPromise;
    resolve = resolvePromise;
  });
  return { promise, reject, resolve };
}

function createTrajectoryHarness(client) {
  const runtime = createHookRuntime();
  const moduleObject = loadModule(
    "apps/web/src/features/trajectory-observability/use-trajectory-action-panel-state.ts",
    (moduleName) => {
      if (moduleName === "react") return runtime.react;
      if (moduleName === "@/shared/sdk/focus-agent-provider") {
        return { useFocusAgent: () => ({ client }) };
      }
      if (moduleName === "./trajectory-action-panel-helpers") {
        return {
          buildTrajectoryActionRequest: (options) => ({
            answer_substring_chars: Number(options.answerSubstringChars),
            case_id_prefix: options.caseIdPrefix,
            copy_answer_substring: options.copyAnswerSubstring,
            copy_tool_trajectory: options.copyToolTrajectory,
          }),
        };
      }
      throw new Error(`Unexpected trajectory import: ${moduleName}`);
    },
  );
  runtime.initialize(
    (props) => moduleObject.useTrajectoryActionPanelState(props),
    {
      batchTurnIds: [],
      hasBatchSelection: false,
      selected: { id: "turn-a" },
    },
  );
  return runtime;
}

function trajectoryClient(overrides = {}) {
  return {
    batchPromoteTrajectoryTurnsPreview: async () => ({}),
    batchReplayCompareTrajectoryTurns: async () => ({}),
    promoteTrajectoryTurn: async () => ({}),
    replayTrajectoryTurn: async () => ({}),
    ...overrides,
  };
}

test("single replay survives an unrelated batch selection change", async () => {
  const request = createDeferred();
  const runtime = createTrajectoryHarness(
    trajectoryClient({ replayTrajectoryTurn: () => request.promise }),
  );
  const action = runtime.output.handleReplay();
  runtime.flush();
  assert.equal(runtime.output.runningAction, "replay");

  runtime.render({
    batchTurnIds: ["batch-a", "batch-b"],
    hasBatchSelection: true,
    selected: { id: "turn-a" },
  });
  assert.equal(runtime.output.runningAction, "replay");

  const result = { marker: "single-result" };
  request.resolve(result);
  await action;
  runtime.flush();
  assert.equal(runtime.output.replayResult, result);
  assert.equal(runtime.output.runningAction, null);
  runtime.unmount();
});

test("batch replay survives an unrelated single selection change", async () => {
  const request = createDeferred();
  const runtime = createTrajectoryHarness(
    trajectoryClient({ batchReplayCompareTrajectoryTurns: () => request.promise }),
  );
  runtime.render({
    batchTurnIds: ["batch-a", "batch-b"],
    hasBatchSelection: true,
    selected: { id: "turn-a" },
  });
  const action = runtime.output.handleBatchReplayCompare();
  runtime.flush();
  assert.equal(runtime.output.runningAction, "batchReplay");

  runtime.render({
    batchTurnIds: ["batch-a", "batch-b"],
    hasBatchSelection: true,
    selected: { id: "turn-b" },
  });
  assert.equal(runtime.output.runningAction, "batchReplay");

  const result = { marker: "batch-result" };
  request.resolve(result);
  await action;
  runtime.flush();
  assert.equal(runtime.output.batchReplayResult, result);
  assert.equal(runtime.output.runningAction, null);
  runtime.unmount();
});

test("duplicate single actions are ignored while a request is in flight", async () => {
  const request = createDeferred();
  let calls = 0;
  const runtime = createTrajectoryHarness(
    trajectoryClient({
      replayTrajectoryTurn: () => {
        calls += 1;
        return request.promise;
      },
    }),
  );
  const first = runtime.output.handleReplay();
  runtime.flush();
  const duplicate = runtime.output.handleReplay();
  assert.equal(calls, 1);

  request.resolve({ marker: "only-result" });
  await Promise.all([first, duplicate]);
  runtime.flush();
  assert.equal(runtime.output.runningAction, null);
  runtime.unmount();
});

test("a stale single response cannot overwrite a newer selection result", async () => {
  const requests = new Map([
    ["turn-a", createDeferred()],
    ["turn-b", createDeferred()],
  ]);
  const runtime = createTrajectoryHarness(
    trajectoryClient({
      replayTrajectoryTurn: (turnId) => requests.get(turnId).promise,
    }),
  );
  const staleAction = runtime.output.handleReplay();
  runtime.flush();

  runtime.render({
    batchTurnIds: [],
    hasBatchSelection: false,
    selected: { id: "turn-b" },
  });
  assert.equal(runtime.output.runningAction, null);
  const currentAction = runtime.output.handleReplay();
  runtime.flush();

  const currentResult = { marker: "turn-b-result" };
  requests.get("turn-b").resolve(currentResult);
  await currentAction;
  runtime.flush();
  assert.equal(runtime.output.replayResult, currentResult);

  requests.get("turn-a").resolve({ marker: "stale-turn-a-result" });
  await staleAction;
  runtime.flush();
  assert.equal(runtime.output.replayResult, currentResult);
  assert.equal(runtime.output.runningAction, null);
  runtime.unmount();
});

function createAttentionHarness() {
  const runtime = createHookRuntime();
  let refetchCalls = 0;
  const query = {
    data: { current_cursor: null },
    isFetching: false,
    refetch: async () => {
      refetchCalls += 1;
    },
  };
  const state = { threadState: { version: 1 } };
  const reviewed = {
    error: null,
    isPending: false,
    mutateAsync: async () => {},
    reset: () => {},
    variables: undefined,
  };
  const moduleObject = loadModule(
    "apps/web/src/features/attention/use-thread-attention.ts",
    (moduleName) => {
      if (moduleName === "react") return runtime.react;
      if (moduleName === "@tanstack/react-query") {
        return {
          useMutation: () => reviewed,
          useQuery: () => query,
          useQueryClient: () => ({ invalidateQueries: () => {} }),
        };
      }
      if (moduleName === "@/features/thread/use-thread-state") {
        return { useThreadState: () => ({ data: state.threadState }) };
      }
      if (moduleName === "@/shared/query/query-keys") {
        return { queryKeys: { threadAttention: (threadId) => [threadId] } };
      }
      if (moduleName === "@/shared/sdk/focus-agent-provider") {
        return { useFocusAgent: () => ({ client: {}, ready: true }) };
      }
      if (moduleName === "./attention-panel-state") {
        return {
          attentionCursorKey: (cursor) =>
            cursor ? JSON.stringify(cursor) : "",
        };
      }
      throw new Error(`Unexpected attention import: ${moduleName}`);
    },
  );
  runtime.initialize(
    (threadId) => moduleObject.useThreadAttention(threadId),
    "thread-1",
  );
  return {
    query,
    refetchCalls: () => refetchCalls,
    runtime,
    state,
  };
}

test("thread updates during attention fetch trigger one trailing refetch", () => {
  const harness = createAttentionHarness();
  harness.query.isFetching = true;
  harness.runtime.render("thread-1");

  harness.state.threadState = { version: 2 };
  harness.runtime.render("thread-1");
  harness.state.threadState = { version: 3 };
  harness.runtime.render("thread-1");
  assert.equal(harness.refetchCalls(), 0);

  harness.query.isFetching = false;
  harness.runtime.render("thread-1");
  assert.equal(harness.refetchCalls(), 1);

  harness.state.threadState = { version: 4 };
  harness.runtime.render("thread-1");
  assert.equal(harness.refetchCalls(), 2);
  harness.runtime.unmount();
});

function extractFunction(sourceText, functionName) {
  const start = sourceText.search(
    new RegExp(`function\\s+${functionName}\\s*\\(`),
  );
  assert.notEqual(start, -1, `Function ${functionName} not found`);
  let depth = 0;
  for (let index = start; index < sourceText.length; index += 1) {
    if (sourceText[index] === "{") depth += 1;
    if (sourceText[index] === "}") {
      depth -= 1;
      if (depth === 0) return sourceText.slice(start, index + 1);
    }
  }
  throw new Error(`Function ${functionName} is missing a closing brace`);
}

function loadSafeSourceHref() {
  const sourcePath = path.join(
    repoRoot,
    "apps/web/src/pages/productivity/productivity-page.tsx",
  );
  const sourceText = extractFunction(
    readFileSync(sourcePath, "utf8"),
    "safeSourceHref",
  );
  const moduleObject = { exports: {} };
  vm.runInNewContext(
    `${transpile(sourceText, sourcePath)}\nmodule.exports = safeSourceHref;`,
    {
      exports: moduleObject.exports,
      module: moduleObject,
      URL,
      window: {
        location: {
          href: "https://agent.example/productivity",
          origin: "https://agent.example",
        },
      },
    },
  );
  return moduleObject.exports;
}

test("source links allow same-origin relative URLs without weakening XSS checks", () => {
  const safeSourceHref = loadSafeSourceHref();
  assert.equal(
    safeSourceHref("/notes/42?from=task#source"),
    "https://agent.example/notes/42?from=task#source",
  );
  assert.equal(
    safeSourceHref("./notes/42"),
    "https://agent.example/notes/42",
  );
  assert.equal(
    safeSourceHref("https://external.example/source"),
    "https://external.example/source",
  );

  for (const unsafeUrl of [
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "//external.example/source",
    "\\\\external.example\\source",
  ]) {
    assert.equal(safeSourceHref(unsafeUrl), null, unsafeUrl);
  }
});

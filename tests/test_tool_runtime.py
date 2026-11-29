import json
import threading
import time
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import Future

import pytest
from langchain.tools import tool

from focus_agent.capabilities.tool_invocation import (
    ToolInvocationTimeoutError,
    invoke_tool,
    tool_invocation_runtime_snapshot,
)
from focus_agent.capabilities.tool_registry import ToolRuntimeMeta
from focus_agent.capabilities.tool_runtime import (
    ToolExecutionInput,
    ToolResultCacheStore,
    build_tool_approval_interrupt_payload,
    classify_tool_parallel_execution,
    execute_tool_calls,
    is_tool_approval_approved,
)
from focus_agent.core.types import ContextBudget


def test_tool_runtime_classifies_parallel_execution_safely():
    parallel = classify_tool_parallel_execution(ToolRuntimeMeta(parallel_safe=True))
    side_effect = classify_tool_parallel_execution(
        ToolRuntimeMeta(parallel_safe=True, side_effect=True, side_effect_kind="workspace_write")
    )
    default = classify_tool_parallel_execution(ToolRuntimeMeta())

    assert parallel.can_run_in_parallel is True
    assert parallel.mode == "parallel_safe"
    assert side_effect.can_run_in_parallel is False
    assert side_effect.mode == "serialized_side_effect"
    assert "workspace_write" in side_effect.reason
    assert default.can_run_in_parallel is False
    assert default.mode == "serialized_runtime"


def test_tool_runtime_builds_and_parses_tool_approval_contract():
    @tool
    def risky_write(name: str) -> str:
        """Risky write tool."""
        return f"wrote:{name}"

    risky_write.metadata = {
        "requires_approval": True,
        "risk_level": "high",
        "sensitive_args": ("name",),
    }
    item = ToolExecutionInput(
        index=0,
        tool_call_id="call-approval",
        tool_name="risky_write",
        args={"name": "alpha", "api_token": "secret-token", "customer_id": "public"},
        tool=risky_write,
        runtime=ToolRuntimeMeta.from_tool(risky_write),
    )

    payload = build_tool_approval_interrupt_payload(item)
    assert payload["kind"] == "tool_approval"
    assert payload["tool_name"] == "risky_write"
    assert payload["tool_call_id"] == "call-approval"
    assert "args" not in payload
    assert payload["redacted_args"] == {
        "name": "[REDACTED]",
        "api_token": "[REDACTED]",
        "customer_id": "public",
    }
    assert payload["risk_level"] == "high"
    assert payload["policy_version"] == "tool_approval.v2"
    assert payload["interrupt_id"].startswith("tool-approval:call-approval:")
    assert isinstance(payload["created_at"], str)
    assert (
        is_tool_approval_approved(
            {
                "kind": "tool_approval",
                "interrupt_id": payload["interrupt_id"],
                "tool_call_id": "call-approval",
                "approved": True,
            },
            interrupt_id=payload["interrupt_id"],
            tool_call_id="call-approval",
        )
        is True
    )
    assert (
        is_tool_approval_approved(
            {"kind": "tool_approval", "approved": True},
            interrupt_id=payload["interrupt_id"],
            tool_call_id="call-approval",
        )
        is False
    )
    assert (
        is_tool_approval_approved(
            {
                "kind": "tool_approval",
                "interrupt_id": payload["interrupt_id"],
                "tool_call_id": "other-call",
                "approved": True,
            },
            interrupt_id=payload["interrupt_id"],
            tool_call_id="call-approval",
        )
        is False
    )
    assert is_tool_approval_approved({"kind": "merge_review", "approved": True}) is False


def test_tool_runtime_uses_fallback_handler_when_primary_tool_fails():
    @tool
    def unstable_search(query: str) -> str:
        """Primary lookup that fails."""
        raise RuntimeError(f"primary failed: {query}")

    def _fallback_handler(error: Exception, args: dict[str, object]) -> str:
        return json.dumps(
            {
                "provider": "fallback",
                "query": args["query"],
                "error": str(error),
            },
            ensure_ascii=False,
        )

    unstable_search.metadata = {
        "parallel_safe": True,
        "fallback_group": "search",
        "fallback_handler": _fallback_handler,
    }

    result = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-1",
                tool_name="unstable_search",
                args={"query": "focus"},
                tool=unstable_search,
                runtime=ToolRuntimeMeta.from_tool(unstable_search),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=ToolResultCacheStore(),
    )[0]

    payload = json.loads(result.message.content)
    assert result.message.status == "success"
    assert payload["provider"] == "fallback"
    assert payload["query"] == "focus"
    assert result.message.artifact["runtime"]["fallback_used"] is True
    assert result.message.artifact["runtime"]["fallback_group"] == "search"


def test_tool_runtime_emits_parallel_and_cache_hit_events(monkeypatch):
    events = []

    monkeypatch.setattr(
        "focus_agent.capabilities.tool_events.get_stream_writer",
        lambda: lambda event: events.append(event),
    )

    @tool
    def cacheable_lookup(name: str) -> str:
        """Cacheable lookup."""
        return name

    cacheable_lookup.metadata = {
        "parallel_safe": True,
        "cacheable": True,
        "cache_scope": "thread",
    }

    runtime = ToolRuntimeMeta.from_tool(cacheable_lookup)
    cache_store = ToolResultCacheStore()

    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-a",
                tool_name="cacheable_lookup",
                args={"name": "alpha"},
                tool=cacheable_lookup,
                runtime=runtime,
            ),
            ToolExecutionInput(
                index=1,
                tool_call_id="call-b",
                tool_name="cacheable_lookup",
                args={"name": "alpha"},
                tool=cacheable_lookup,
                runtime=runtime,
            ),
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "thread:test", 1: "thread:test"},
    )
    first_run_events = list(events)
    events.clear()

    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-c",
                tool_name="cacheable_lookup",
                args={"name": "alpha"},
                tool=cacheable_lookup,
                runtime=runtime,
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "thread:test"},
    )

    assert any(event["stage"] == "parallel_dispatch" for event in first_run_events)
    assert any(event["stage"] == "cache_hit" for event in events)


def test_tool_runtime_deduplicates_identical_cacheable_calls_in_parallel_batch():
    call_count = 0

    @tool
    def cacheable_lookup(name: str) -> str:
        """Cacheable lookup."""
        nonlocal call_count
        call_count += 1
        return f"value:{name}"

    cacheable_lookup.metadata = {
        "parallel_safe": True,
        "cacheable": True,
        "cache_scope": "thread",
    }
    runtime = ToolRuntimeMeta.from_tool(cacheable_lookup)

    results = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-a",
                tool_name="cacheable_lookup",
                args={"name": "alpha"},
                tool=cacheable_lookup,
                runtime=runtime,
            ),
            ToolExecutionInput(
                index=1,
                tool_call_id="call-b",
                tool_name="cacheable_lookup",
                args={"name": "alpha"},
                tool=cacheable_lookup,
                runtime=runtime,
            ),
        ],
        context_budget=ContextBudget(),
        cache_store=ToolResultCacheStore(),
        cache_scope_keys={0: "thread:test", 1: "thread:test"},
    )

    assert call_count == 1
    assert [result.message.tool_call_id for result in results] == ["call-a", "call-b"]
    assert [result.message.content for result in results] == ["value:alpha", "value:alpha"]
    assert results[1].message.artifact["runtime"]["deduplicated"] is True
    assert results[1].message.artifact["runtime"]["cache_hit"] is True


def test_tool_runtime_deduplicates_fallback_results_in_parallel_batch():
    primary_count = 0
    fallback_count = 0

    @tool
    def unstable_lookup(query: str) -> str:
        """Lookup that uses fallback."""
        nonlocal primary_count
        primary_count += 1
        raise RuntimeError("primary down")

    def _fallback_handler(_error: Exception, args: dict[str, object]) -> str:
        nonlocal fallback_count
        fallback_count += 1
        return f"fallback:{args['query']}"

    unstable_lookup.metadata = {
        "parallel_safe": True,
        "cacheable": True,
        "cache_scope": "thread",
        "fallback_group": "lookup",
        "fallback_handler": _fallback_handler,
    }
    runtime = ToolRuntimeMeta.from_tool(unstable_lookup)

    results = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-a",
                tool_name="unstable_lookup",
                args={"query": "focus"},
                tool=unstable_lookup,
                runtime=runtime,
            ),
            ToolExecutionInput(
                index=1,
                tool_call_id="call-b",
                tool_name="unstable_lookup",
                args={"query": "focus"},
                tool=unstable_lookup,
                runtime=runtime,
            ),
        ],
        context_budget=ContextBudget(),
        cache_store=ToolResultCacheStore(),
        cache_scope_keys={0: "thread:test", 1: "thread:test"},
    )

    assert primary_count == 1
    assert fallback_count == 1
    assert [result.message.status for result in results] == ["success", "success"]
    assert [result.message.content for result in results] == ["fallback:focus", "fallback:focus"]
    assert results[1].message.artifact["runtime"]["fallback_used"] is True
    assert results[1].message.artifact["runtime"]["deduplicated"] is True


def test_tool_runtime_branch_scope_does_not_leak_between_branches():
    call_count = 0

    @tool
    def branch_lookup(name: str) -> str:
        """Branch-scoped lookup."""
        nonlocal call_count
        call_count += 1
        return name

    branch_lookup.metadata = {
        "parallel_safe": True,
        "cacheable": True,
        "cache_scope": "branch",
    }

    runtime = ToolRuntimeMeta.from_tool(branch_lookup)
    cache_store = ToolResultCacheStore()

    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-a",
                tool_name="branch_lookup",
                args={"name": "alpha"},
                tool=branch_lookup,
                runtime=runtime,
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "branch:one"},
    )
    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-b",
                tool_name="branch_lookup",
                args={"name": "alpha"},
                tool=branch_lookup,
                runtime=runtime,
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "branch:one"},
    )
    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-c",
                tool_name="branch_lookup",
                args={"name": "alpha"},
                tool=branch_lookup,
                runtime=runtime,
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "branch:two"},
    )

    assert call_count == 2


def test_tool_result_cache_store_evicts_least_recent_entries():
    cache_store = ToolResultCacheStore(max_entries_per_scope=2)
    cache_store.set("thread:demo:first", "one")
    cache_store.set("thread:demo:second", "two")

    assert cache_store.get("thread:demo:first") == "one"

    cache_store.set("thread:demo:third", "three")

    assert cache_store.get("thread:demo:first") == "one"
    assert cache_store.get("thread:demo:second") is None
    assert cache_store.get("thread:demo:third") == "three"


def test_tool_runtime_side_effect_invalidates_named_cache_namespaces():
    read_count = 0

    @tool
    def read_lookup(name: str) -> str:
        """Cacheable read tool."""
        nonlocal read_count
        read_count += 1
        return name

    @tool
    def write_lookup(name: str) -> str:
        """Side-effect tool."""
        return f"wrote:{name}"

    read_lookup.metadata = {
        "parallel_safe": True,
        "cacheable": True,
        "cache_scope": "thread",
    }
    write_lookup.metadata = {
        "side_effect": True,
    }

    cache_store = ToolResultCacheStore()

    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="read-1",
                tool_name="read_lookup",
                args={"name": "alpha"},
                tool=read_lookup,
                runtime=ToolRuntimeMeta.from_tool(read_lookup),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "thread:demo"},
    )
    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="write-1",
                tool_name="write_lookup",
                args={"name": "alpha"},
                tool=write_lookup,
                runtime=ToolRuntimeMeta.from_tool(write_lookup),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "thread:demo"},
        invalidation_scope_keys=["thread:demo"],
    )
    execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="read-2",
                tool_name="read_lookup",
                args={"name": "alpha"},
                tool=read_lookup,
                runtime=ToolRuntimeMeta.from_tool(read_lookup),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "thread:demo"},
    )

    assert read_count == 2


def test_tool_runtime_reports_parameter_validation_errors_without_invoking_tool(monkeypatch):
    events = []

    monkeypatch.setattr(
        "focus_agent.capabilities.tool_events.get_stream_writer",
        lambda: lambda event: events.append(event),
    )
    invoked = False
    fallback_count = 0

    @tool
    def validated_lookup(name: str) -> str:
        """Lookup with runtime argument validation."""
        nonlocal invoked
        invoked = True
        return name

    def _validator(args: dict[str, object]) -> None:
        if not str(args.get("name") or "").strip():
            raise ValueError("name is required")

    def _fallback_handler(_error: Exception, _args: dict[str, object]) -> str:
        nonlocal fallback_count
        fallback_count += 1
        return "fallback"

    validated_lookup.metadata = {
        "validator": _validator,
        "fallback_handler": _fallback_handler,
    }

    result = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-validation",
                tool_name="validated_lookup",
                args={"name": ""},
                tool=validated_lookup,
                runtime=ToolRuntimeMeta.from_tool(validated_lookup),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=ToolResultCacheStore(),
    )[0]
    payload = json.loads(result.message.content)

    assert invoked is False
    assert fallback_count == 0
    assert result.message.status == "error"
    assert "parameter validation failed" in payload["error"]
    assert result.message.artifact["runtime"]["validation_failed"] is True
    assert result.message.artifact["runtime"]["fallback_used"] is False
    assert any(event["stage"] == "validation_error" for event in events)


def test_tool_runtime_times_out_read_only_tool_without_fallback_or_cache(monkeypatch):
    fallback_count = 0
    release = threading.Event()
    done_callbacks = []

    def capture_done_callback(future, callback):
        done_callbacks.append((future, callback))

    monkeypatch.setattr(Future, "add_done_callback", capture_done_callback)
    before_snapshot = tool_invocation_runtime_snapshot()
    before_active = before_snapshot["timeout_active"]

    @tool
    def slow_lookup(name: str) -> str:
        """Read-only lookup blocked until the test releases it."""
        release.wait(timeout=5)
        return f"value:{name}"

    def _fallback_handler(_error: Exception, args: dict[str, object]) -> str:
        nonlocal fallback_count
        fallback_count += 1
        return f"fallback:{args['name']}"

    slow_lookup.metadata = {
        "parallel_safe": True,
        "cacheable": True,
        "cache_scope": "thread",
        "timeout_seconds": 0.05,
        "fallback_group": "lookup",
        "fallback_handler": _fallback_handler,
    }

    cache_store = ToolResultCacheStore()

    started = time.perf_counter()
    result = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-timeout",
                tool_name="slow_lookup",
                args={"name": "alpha"},
                tool=slow_lookup,
                runtime=ToolRuntimeMeta.from_tool(slow_lookup),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "thread:test"},
    )[0]
    elapsed = time.perf_counter() - started

    payload = json.loads(result.message.content)

    assert elapsed < 0.16
    assert result.message.status == "error"
    assert "timed out" in payload["error"]
    assert fallback_count == 0
    assert cache_store.thread == {}
    assert result.message.artifact["runtime"]["timed_out"] is True
    assert result.message.artifact["runtime"]["timeout_seconds"] == 0.05
    assert result.message.artifact["runtime"]["fallback_used"] is False
    after_snapshot = tool_invocation_runtime_snapshot()
    assert after_snapshot["timeout_total"] >= before_snapshot["timeout_total"] + 1
    assert after_snapshot["timeout_active"] == before_active + 1
    assert done_callbacks

    release.set()
    timed_out_future = done_callbacks[0][0]
    timed_out_future.result(timeout=5)
    assert tool_invocation_runtime_snapshot()["timeout_active"] == before_active + 1
    for future, callback in done_callbacks:
        callback(future)
    assert tool_invocation_runtime_snapshot()["timeout_active"] == before_active


def test_tool_timeout_active_gauge_drops_when_timed_out_tool_finishes(monkeypatch):
    release = threading.Event()
    finished = threading.Event()
    done_callbacks = []

    def capture_done_callback(future, callback):
        done_callbacks.append((future, callback))

    monkeypatch.setattr(Future, "add_done_callback", capture_done_callback)

    @tool
    def blocked_lookup(name: str) -> str:
        """Read-only lookup blocked until the test releases it."""
        try:
            release.wait(timeout=5)
            return f"value:{name}"
        finally:
            finished.set()

    blocked_lookup.metadata = {"parallel_safe": True, "timeout_seconds": 0.05}
    before_active = tool_invocation_runtime_snapshot()["timeout_active"]

    with pytest.raises(ToolInvocationTimeoutError):
        invoke_tool(
            ToolExecutionInput(
                index=0,
                tool_call_id="call-blocked",
                tool_name="blocked_lookup",
                args={"name": "alpha"},
                tool=blocked_lookup,
                runtime=ToolRuntimeMeta.from_tool(blocked_lookup),
            )
        )
    assert tool_invocation_runtime_snapshot()["timeout_active"] == before_active + 1
    assert done_callbacks

    release.set()
    assert finished.wait(timeout=5)
    timed_out_future = done_callbacks[0][0]
    timed_out_future.result(timeout=5)
    assert tool_invocation_runtime_snapshot()["timeout_active"] == before_active + 1
    for future, callback in done_callbacks:
        callback(future)
    assert tool_invocation_runtime_snapshot()["timeout_active"] == before_active


def test_tool_runtime_reports_cancelled_tools_without_fallback_or_cache():
    fallback_count = 0

    @tool
    def cancelled_lookup(name: str) -> str:
        """Lookup that is cancelled upstream."""
        raise FutureCancelledError(f"cancelled:{name}")

    def _fallback_handler(_error: Exception, args: dict[str, object]) -> str:
        nonlocal fallback_count
        fallback_count += 1
        return f"fallback:{args['name']}"

    cancelled_lookup.metadata = {
        "cacheable": True,
        "cache_scope": "thread",
        "fallback_handler": _fallback_handler,
    }

    cache_store = ToolResultCacheStore()
    result = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="call-cancelled",
                tool_name="cancelled_lookup",
                args={"name": "alpha"},
                tool=cancelled_lookup,
                runtime=ToolRuntimeMeta.from_tool(cancelled_lookup),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=cache_store,
        cache_scope_keys={0: "thread:test"},
    )[0]
    payload = json.loads(result.message.content)

    assert result.message.status == "error"
    assert "cancelled:alpha" in payload["error"]
    assert fallback_count == 0
    assert cache_store.thread == {}
    assert result.message.artifact["runtime"]["cancelled"] is True
    assert result.message.artifact["runtime"]["fallback_used"] is False


def test_tool_runtime_does_not_apply_runtime_timeout_to_side_effect_tools():
    writes: list[str] = []

    @tool
    def write_lookup(name: str) -> str:
        """Side-effect tool that should not be detached on timeout."""
        time.sleep(0.08)
        writes.append(name)
        return f"wrote:{name}"

    write_lookup.metadata = {
        "side_effect": True,
        "timeout_seconds": 0.01,
    }

    started = time.perf_counter()
    result = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="write-timeout",
                tool_name="write_lookup",
                args={"name": "alpha"},
                tool=write_lookup,
                runtime=ToolRuntimeMeta.from_tool(write_lookup),
            )
        ],
        context_budget=ContextBudget(),
        cache_store=ToolResultCacheStore(),
    )[0]
    elapsed = time.perf_counter() - started

    assert elapsed >= 0.06
    assert result.message.status == "success"
    assert result.message.content == "wrote:alpha"
    assert writes == ["alpha"]
    assert result.message.artifact["runtime"]["side_effect_serialized"] is True


def test_tool_runtime_serializes_side_effects_even_when_marked_parallel_safe(monkeypatch):
    events = []
    sequence: list[str] = []

    monkeypatch.setattr(
        "focus_agent.capabilities.tool_events.get_stream_writer",
        lambda: lambda event: events.append(event),
    )

    @tool
    def read_lookup(name: str) -> str:
        """Parallel-safe read."""
        sequence.append(f"read:{name}")
        return name

    @tool
    def write_lookup(name: str) -> str:
        """Side-effect write."""
        sequence.append(f"write:{name}")
        return f"wrote:{name}"

    read_lookup.metadata = {
        "parallel_safe": True,
    }
    write_lookup.metadata = {
        "parallel_safe": True,
        "side_effect": True,
        "side_effect_kind": "workspace_write",
    }

    results = execute_tool_calls(
        [
            ToolExecutionInput(
                index=0,
                tool_call_id="read-a",
                tool_name="read_lookup",
                args={"name": "a"},
                tool=read_lookup,
                runtime=ToolRuntimeMeta.from_tool(read_lookup),
            ),
            ToolExecutionInput(
                index=1,
                tool_call_id="write-b",
                tool_name="write_lookup",
                args={"name": "b"},
                tool=write_lookup,
                runtime=ToolRuntimeMeta.from_tool(write_lookup),
            ),
            ToolExecutionInput(
                index=2,
                tool_call_id="read-c",
                tool_name="read_lookup",
                args={"name": "c"},
                tool=read_lookup,
                runtime=ToolRuntimeMeta.from_tool(read_lookup),
            ),
        ],
        context_budget=ContextBudget(),
        cache_store=ToolResultCacheStore(),
    )

    assert sequence == ["read:a", "write:b", "read:c"]
    assert [result.message.content for result in results] == ["a", "wrote:b", "c"]
    assert results[1].message.artifact["runtime"]["side_effect_serialized"] is True
    assert results[1].message.artifact["runtime"]["side_effect_kind"] == "workspace_write"
    assert any(event["stage"] == "serialized_side_effect" for event in events)

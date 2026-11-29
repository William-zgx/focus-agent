import json
import threading
import time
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
    execute_tool_calls,
)
from focus_agent.core.types import ContextBudget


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

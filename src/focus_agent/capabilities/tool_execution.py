from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from ..core.context.tool_observations import trim_tool_observation
from ..core.context_tool_observation_compaction import _unretrievable_tool_observation
from ..core.types import ContextBudget
from ..observability.tracing import start_trace_span
from .tool_cache import ToolResultCacheStore, cache_key
from .tool_events import emit_runtime_tool_event
from .tool_execution_types import ToolExecutionInput, ToolExecutionResult, operation_fingerprint
from .tool_invocation import (
    ToolParameterValidationError,
    error_event_payload,
    error_stage_for_exception,
    invoke_tool,
    runtime_info_for_error,
    should_bypass_fallback,
)
from .tool_messages import (
    annotate_tool_result_runtime,
    build_tool_error_message,
    build_tool_message,
    observation_message_status,
)


def execute_single(
    item: ToolExecutionInput,
    context_budget: ContextBudget,
    cache_store: ToolResultCacheStore | None,
    cache_scope_key: str | None,
    parallel_batch_size: int | None,
    observation_saver: Callable[..., str | None] | None = None,
    observation_thread_id: str | None = None,
) -> ToolExecutionResult:
    started_at = time.perf_counter()
    fingerprint = operation_fingerprint(item.tool_name, item.args, item.runtime)
    if item.runtime.side_effect:
        emit_runtime_tool_event(
            item=item,
            stage="serialized_side_effect",
            side_effect_kind=item.runtime.side_effect_kind,
        )
    with start_trace_span(
        name="focus_agent.tool",
        attributes={
            "focus_agent.tool.name": item.tool_name,
            "focus_agent.tool.index": item.index,
            "focus_agent.tool.cache_scope": cache_scope_key or "thread:default",
            "focus_agent.tool.parallel_batch_size": parallel_batch_size or 1,
        },
    ) as span:
        result = execute_single_untraced(
            item,
            context_budget=context_budget,
            cache_store=cache_store,
            cache_scope_key=cache_scope_key,
            parallel_batch_size=parallel_batch_size,
            observation_saver=observation_saver,
            observation_thread_id=observation_thread_id,
        )
        duration_ms = (time.perf_counter() - started_at) * 1000
        annotate_tool_result_runtime(
            result,
            {
                **span.runtime_payload(),
                "duration_ms": round(duration_ms, 3),
                "operation_fingerprint": fingerprint,
                "operation_fingerprint_redacted_args": bool(fingerprint),
            },
            harness_operation_metadata={
                key: value
                for key, value in {
                    "operation_id": item.runtime.operation_id,
                    "execution_version": item.runtime.execution_version,
                    "superseded_by": item.runtime.superseded_by,
                }.items()
                if value
            },
        )
        return result


def execute_single_untraced(
    item: ToolExecutionInput,
    context_budget: ContextBudget,
    cache_store: ToolResultCacheStore | None,
    cache_scope_key: str | None,
    parallel_batch_size: int | None,
    observation_saver: Callable[..., str | None] | None = None,
    observation_thread_id: str | None = None,
) -> ToolExecutionResult:
    try:
        if item.runtime.validator is not None:
            try:
                item.runtime.validator(item.args)
            except Exception as validation_exc:  # noqa: BLE001
                raise ToolParameterValidationError(
                    tool_name=item.tool_name,
                    error=validation_exc,
                ) from validation_exc
        item_cache_key = cache_key(item=item, cache_scope_key=cache_scope_key)
        cached_observation = (
            cache_store.get(item_cache_key) if item_cache_key and cache_store is not None else None
        )
        if cached_observation is not None:
            observation = cached_observation or ""
            result = _build_success_result(
                item,
                observation,
                context_budget=context_budget,
                parallel_batch_size=parallel_batch_size,
                cache_hit=True,
                extra_runtime_info=side_effect_runtime_info(item),
                observation_saver=observation_saver,
                observation_thread_id=observation_thread_id,
            )
            emit_runtime_tool_event(
                item=item,
                stage="cache_hit",
                cache_scope=(cache_scope_key or "thread:default"),
            )
            return result
    except Exception as exc:  # noqa: BLE001
        emit_runtime_tool_event(
            item=item,
            stage=error_stage_for_exception(exc),
            error=str(exc),
            **error_event_payload(exc),
        )
        return ToolExecutionResult(
            index=item.index,
            message=build_tool_error_message(
                tool_call_id=item.tool_call_id,
                tool_name=item.tool_name,
                args=item.args,
                error=exc,
                runtime_info=runtime_info_for_error(
                    exc=exc, parallel_batch_size=parallel_batch_size
                ),
            ),
        )

    try:
        emit_runtime_tool_event(item=item, stage="invoke")
        observation = invoke_tool(item)
        text = str(observation)
        if item_cache_key and cache_store is not None:
            cache_store.set(item_cache_key, text)
        return _build_success_result(
            item,
            text,
            context_budget=context_budget,
            parallel_batch_size=parallel_batch_size,
            extra_runtime_info=side_effect_runtime_info(item),
            observation_saver=observation_saver,
            observation_thread_id=observation_thread_id,
        )
    except Exception as exc:  # noqa: BLE001
        if item.runtime.fallback_handler is not None and not should_bypass_fallback(exc):
            try:
                emit_runtime_tool_event(
                    item=item,
                    stage="fallback_attempt",
                    fallback_group=item.runtime.fallback_group,
                    error=str(exc),
                )
                fallback_observation = item.runtime.fallback_handler(exc, item.args)
                fallback_text = str(fallback_observation)
                result = _build_success_result(
                    item,
                    fallback_text,
                    context_budget=context_budget,
                    parallel_batch_size=parallel_batch_size,
                    fallback_used=True,
                    extra_runtime_info=side_effect_runtime_info(item),
                    observation_saver=observation_saver,
                    observation_thread_id=observation_thread_id,
                )
                emit_runtime_tool_event(
                    item=item,
                    stage="fallback_success",
                    fallback_group=item.runtime.fallback_group,
                )
                return result
            except Exception as fallback_exc:  # noqa: BLE001
                emit_runtime_tool_event(
                    item=item,
                    stage="fallback_error",
                    fallback_group=item.runtime.fallback_group,
                    error=str(fallback_exc),
                )
                exc = fallback_exc
        emit_runtime_tool_event(
            item=item,
            stage=error_stage_for_exception(exc),
            error=str(exc),
            **error_event_payload(exc),
        )
        return ToolExecutionResult(
            index=item.index,
            message=build_tool_error_message(
                tool_call_id=item.tool_call_id,
                tool_name=item.tool_name,
                args=item.args,
                error=exc,
                runtime_info=runtime_info_for_error(
                    exc=exc, parallel_batch_size=parallel_batch_size
                ),
            ),
        )


def _build_success_result(
    item: ToolExecutionInput,
    observation: str,
    *,
    context_budget: ContextBudget,
    parallel_batch_size: int | None,
    cache_hit: bool = False,
    fallback_used: bool = False,
    extra_runtime_info: dict[str, Any] | None = None,
    observation_saver: Callable[..., str | None] | None = None,
    observation_thread_id: str | None = None,
) -> ToolExecutionResult:
    trimmed, trim_runtime, prompt_observation = trim_success(
        observation,
        tool_name=item.tool_name,
        tool_call_id=item.tool_call_id,
        context_budget=context_budget,
        max_chars=item.runtime.max_observation_chars,
        observation_saver=observation_saver,
        observation_thread_id=observation_thread_id,
    )
    runtime_info: dict[str, Any] = {
        "cache_hit": cache_hit,
        "fallback_used": fallback_used,
    }
    if fallback_used:
        runtime_info["fallback_group"] = item.runtime.fallback_group
    runtime_info["parallel_batch_size"] = (
        parallel_batch_size if (parallel_batch_size or 0) > 1 else None
    )
    runtime_info.update(extra_runtime_info or {})
    runtime_info.update(trim_runtime)
    return ToolExecutionResult(
        index=item.index,
        cache_hit=cache_hit,
        message=build_tool_message(
            content=trimmed,
            tool_call_id=item.tool_call_id,
            tool_name=item.tool_name,
            prompt_observation=prompt_observation,
            status=observation_message_status(observation),
            runtime_info=runtime_info,
        ),
    )


def trim_success(
    observation: str,
    *,
    tool_name: str,
    tool_call_id: str,
    context_budget: ContextBudget,
    max_chars: int | None,
    observation_saver: Callable[..., str | None] | None = None,
    observation_thread_id: str | None = None,
) -> tuple[str, dict[str, Any], str | None]:
    trimmed = trim_tool_observation(
        observation,
        tool_name=tool_name,
        budget=context_budget,
        max_chars=max_chars,
    )
    runtime_info: dict[str, Any] = {}
    prompt_observation: str | None = None
    if trimmed != observation:
        runtime_info.update(
            {
                "observation_prompt_compacted": True,
                "observation_original_chars": len(observation),
                "observation_trimmed_chars": len(trimmed),
            }
        )

        fallback_limit = max_chars
        if fallback_limit is None:
            fallback_limit = max(
                1,
                int(context_budget.tool_observation_token_limit)
                * max(1, int(context_budget.chars_per_token)),
            )

        def unavailable(error: str) -> tuple[str, dict[str, Any], str | None]:
            unretrievable = _unretrievable_tool_observation(
                observation,
                tool_name=tool_name,
                max_chars=fallback_limit,
            )
            runtime_info.update(
                {
                    "observation_retrievable": False,
                    "observation_artifact_error": error,
                    "observation_trimmed_chars": len(unretrievable),
                }
            )
            return unretrievable, runtime_info, None

        if tool_name == "artifact_read":
            compacted = _compact_existing_artifact_read(
                observation,
                context_budget=context_budget,
                max_chars=max_chars,
            )
            if compacted is not None:
                runtime_info.update(
                    {
                        "observation_retrievable": False,
                        "observation_existing_artifact": True,
                        "observation_trimmed_chars": len(compacted),
                        "observation_artifact_error": (
                            "artifact_read output was bounded in place; "
                            "the existing artifact reference remains readable."
                        ),
                    }
                )
                return compacted, runtime_info, None
            return unavailable("artifact_read output is not recursively persisted.")

        if observation_saver is None:
            return unavailable("No tool-observation artifact saver is available.")

        try:
            artifact_id = observation_saver(
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                content=observation,
                thread_id=observation_thread_id,
            )
        except Exception as exc:  # noqa: BLE001
            return unavailable(str(exc))
        if not artifact_id:
            return unavailable("Tool-observation artifact was not saved.")
        runtime_info.update(
            {
                "observation_retrievable": True,
                "observation_artifact_id": str(artifact_id),
            }
        )
        prompt_observation = trim_tool_observation(
            observation,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            budget=context_budget,
            max_chars=max(
                160,
                int(
                    context_budget.tool_observation_token_limit
                    if tool_name in {"web_search", "web_fetch"}
                    else context_budget.tool_reference_token_limit
                )
                * max(1, int(context_budget.chars_per_token)),
            ),
            artifactize_for_prompt=True,
            force_artifactize=True,
        )
    return trimmed, runtime_info, prompt_observation


def _compact_existing_artifact_read(
    observation: str,
    *,
    context_budget: ContextBudget,
    max_chars: int | None,
) -> str | None:
    """Keep an existing artifact read usable when its result exceeds the cap."""
    try:
        payload = json.loads(observation)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None

    artifact_id = str(payload.get("artifact_id") or payload.get("artifact_ref") or "").strip()
    if not artifact_id:
        return None
    content = str(payload.get("content") or "")

    def non_negative_int(value: Any, default: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return max(0, number)

    offset = non_negative_int(payload.get("offset"), 0)
    total_chars = max(
        offset + len(content),
        non_negative_int(payload.get("total_chars"), offset + len(content)),
    )
    original_next_offset = payload.get("next_offset")
    if original_next_offset is not None:
        original_next_offset = min(
            total_chars,
            non_negative_int(original_next_offset, total_chars),
        )

    char_budget = max(
        1,
        int(context_budget.tool_observation_token_limit)
        * max(1, int(context_budget.chars_per_token)),
    )
    output_limit = char_budget if max_chars is None else min(char_budget, max(1, int(max_chars)))

    def render(prefix: str) -> str:
        shown_end = min(total_chars, offset + len(prefix))
        next_offset = shown_end if shown_end < total_chars else original_next_offset
        compact = {
            "artifact_id": artifact_id,
            "offset": offset,
            "content": prefix,
            "total_chars": total_chars,
            "next_offset": next_offset,
            "truncated": next_offset is not None,
        }
        return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))

    def fits(candidate: str) -> bool:
        if len(candidate) > output_limit:
            return False
        budgeted = trim_tool_observation(
            candidate,
            tool_name="artifact_read",
            budget=context_budget,
            max_chars=None,
        )
        return budgeted == candidate

    low = 1 if content else 0
    high = len(content)
    best: str | None = None
    while low <= high:
        middle = (low + high) // 2
        candidate = render(content[:middle])
        if fits(candidate):
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def side_effect_runtime_info(item: ToolExecutionInput) -> dict[str, Any]:
    if not item.runtime.side_effect:
        return {}
    runtime_info: dict[str, Any] = {"side_effect_serialized": True}
    if item.runtime.side_effect_kind:
        runtime_info["side_effect_kind"] = item.runtime.side_effect_kind
    return runtime_info

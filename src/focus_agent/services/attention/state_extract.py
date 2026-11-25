from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

MAX_OUTCOMES = 512
MAX_ACTIONS = 512
MAX_HIGHLIGHTS = 12
MAX_OPEN_ITEMS = 32
MAX_DECISIONS = 32
MAX_EVIDENCE = 64
MAX_COMPLETED_OPERATIONS = 32

FAILURE_STATUSES = frozenset(
    {"blocked", "error", "errored", "failed", "failure", "timed_out", "timeout"}
)
HANDOFF_FAILURE_STATUSES = FAILURE_STATUSES | frozenset({"interrupted", "reconciliation_required"})
DEGRADED_STATUSES = frozenset({"degraded", "degraded_answer", "partial"})
SUCCESS_STATUSES = frozenset(
    {"complete", "completed", "done", "ok", "recovered", "succeeded", "success"}
)
ACTIVE_STATUSES = frozenset({"in_progress", "pending", "queued", "running", "started"})
PENDING_STATUSES = frozenset(
    {"awaiting_approval", "awaiting_review", "pending", "proposed", "requested"}
)
DECISION_STATUSES = frozenset({"adopted", "approved", "merged"})
QUIET_TASK_STATUSES = SUCCESS_STATUSES | ACTIVE_STATUSES | frozenset({"answered"})
QUIET_TOOL_FALLBACK_STATUSES = QUIET_TASK_STATUSES | frozenset({"skipped"})

_SINGLE_RECORD_KEYS = (
    "id",
    "status",
    "type",
    "action_id",
    "outcome_id",
    "interrupt_id",
    "tool_call_id",
)


def get_field(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def state_value(state: Any, key: str, default: Any = None) -> Any:
    value = get_field(state, key)
    if value is not None:
        return value
    values = get_field(state, "values")
    if values is not None:
        value = get_field(values, key)
        if value is not None:
            return value
    return default


def text(value: Any, limit: int = 800) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        rendered = value.strip()
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        parts: list[str] = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
                continue
            block_type = str(get_field(block, "type", "text") or "text").lower()
            if block_type not in {"output_text", "text"}:
                continue
            block_text = get_field(block, "text")
            if isinstance(block_text, str):
                parts.append(block_text)
        rendered = "\n".join(part.strip() for part in parts if part.strip()).strip()
    else:
        return ""
    if len(rendered) <= limit:
        return rendered
    return rendered[: limit - 1].rstrip() + "…"


def identifier(record: Any, *names: str) -> str:
    for name in (*names, "id"):
        value = get_field(record, name)
        if value is not None and str(value):
            return str(value)
    return ""


def records(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        if any(key in value for key in _SINGLE_RECORD_KEYS):
            return [value]
        extracted = []
        for key, item in value.items():
            if isinstance(item, Mapping) and not identifier(item):
                item = {**item, "id": str(key)}
            extracted.append(item)
        return extracted
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return list(value)
    return [value]


def message_type(message: Any) -> str:
    kind = str(get_field(message, "type", "") or "").lower()
    if kind:
        return kind
    role = str(get_field(message, "role", "") or "").lower()
    return {"user": "human", "assistant": "ai"}.get(role, role)


def message_id(message: Any) -> str:
    return identifier(message, "message_id")


def last_message_id(messages: list[Any]) -> str | None:
    for message in reversed(messages):
        resolved = message_id(message)
        if resolved:
            return resolved
    return None


def outcomes(state: Any) -> list[Any]:
    return records(state_value(state, "tool_outcomes", []))


def outcome_id(outcome: Any) -> str:
    return identifier(outcome, "outcome_id", "tool_call_id")


def status_of(record: Any) -> str:
    value = get_field(record, "status", "") or ""
    return str(value).lower()


def actions(state: Any) -> list[Any]:
    return records(state_value(state, "branch_actions", []))


def action_id(action: Any) -> str:
    return identifier(action, "action_id")


def merge_records(state: Any, thread_id: str) -> list[tuple[str, str, str, Any]]:
    branch_meta = state_value(state, "branch_meta", {})
    branch_status = str(get_field(branch_meta, "branch_status", "") or "").lower()
    owner_id = identifier(branch_meta, "branch_id") or thread_id
    decision = state_value(state, "merge_decision")
    proposal = state_value(state, "merge_proposal")
    items: list[tuple[str, str, str, Any]] = []
    if proposal and branch_status == "awaiting_merge_review":
        items.append(("proposal", owner_id, "pending", proposal))
    elif decision:
        approved = get_field(decision, "approved") is True
        status = "merged" if approved and branch_status == "merged" else "approved"
        if not approved:
            status = "rejected"
        items.append(("merge_decision", owner_id, status, decision))
    for index, imported in enumerate(records(state_value(state, "merge_queue", []))):
        source_id = identifier(imported, "child_thread_id", "branch_id") or f"{owner_id}:{index}"
        items.append(("proposal", source_id, "merged", imported))
    return items


def interrupts(state: Any) -> list[Any]:
    items = records(state_value(state, "interrupts", []))
    items.extend(records(state_value(state, "__interrupt__", [])))
    return [getattr(item, "value", item) for item in items]


def flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "on"}
    return bool(value)


__all__ = [
    "ACTIVE_STATUSES",
    "DECISION_STATUSES",
    "DEGRADED_STATUSES",
    "FAILURE_STATUSES",
    "HANDOFF_FAILURE_STATUSES",
    "MAX_ACTIONS",
    "MAX_COMPLETED_OPERATIONS",
    "MAX_DECISIONS",
    "MAX_EVIDENCE",
    "MAX_HIGHLIGHTS",
    "MAX_OPEN_ITEMS",
    "MAX_OUTCOMES",
    "PENDING_STATUSES",
    "QUIET_TASK_STATUSES",
    "QUIET_TOOL_FALLBACK_STATUSES",
    "SUCCESS_STATUSES",
    "action_id",
    "actions",
    "flag",
    "get_field",
    "identifier",
    "interrupts",
    "last_message_id",
    "merge_records",
    "message_id",
    "message_type",
    "outcome_id",
    "outcomes",
    "records",
    "state_value",
    "status_of",
    "text",
]

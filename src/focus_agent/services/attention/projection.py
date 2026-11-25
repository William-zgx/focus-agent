from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from focus_agent.core.attention import (
    AttentionCursor,
    AttentionEvidence,
    AttentionItem,
    AttentionPolicy,
    AttentionReason,
    AttentionSnapshot,
    CompletedOperation,
    ResumeExecution,
    ResumePacket,
)
from focus_agent.core.runtime_outcome import (
    normalize_operation_fingerprint,
    normalize_operation_metadata_value,
)

from . import state_extract as se
from .cursor import current_cursor, diff, with_reviewed_time


def goal(state: Any) -> str:
    for key in ("active_goal", "task_brief"):
        if value := se.text(se.state_value(state, key), 1200):
            return value
    fork_brief = se.get_field(se.state_value(state, "branch_meta", {}), "fork_brief", {})
    if value := se.text(se.get_field(fork_brief, "goal"), 1200):
        return value
    task_goal = se.get_field(se.state_value(state, "task_outcome", {}), "user_goal")
    if value := se.text(task_goal, 1200):
        return value
    # State payloads can be truncated to recent messages. Prefer the durable
    # goal/brief above; the earliest retained user message is only a fallback.
    for message in list(se.state_value(state, "messages", []) or []):
        if se.message_type(message) in {"human", "user"}:
            return se.text(se.get_field(message, "content"), 1200)
    return ""


def record_text(record: Any, fallback: str) -> str:
    for key in (
        "title",
        "summary",
        "handoff_message",
        "question",
        "suggested_branch_name",
        "rationale",
    ):
        if rendered := se.text(se.get_field(record, key), 800):
            return rendered
    return fallback


def completed_operations(state: Any) -> tuple[list[CompletedOperation], int]:
    completed: list[CompletedOperation] = []
    seen: set[tuple[str, str]] = set()
    for index, outcome in enumerate(reversed(se.outcomes(state))):
        status = se.status_of(outcome)
        if status not in se.SUCCESS_STATUSES:
            continue
        op_id = normalize_operation_metadata_value(se.get_field(outcome, "operation_id"))
        version = normalize_operation_metadata_value(se.get_field(outcome, "execution_version"))
        if not se.flag(se.get_field(outcome, "side_effect_serialized")) and not (op_id or version):
            continue
        fingerprint = normalize_operation_fingerprint(
            se.get_field(outcome, "operation_fingerprint")
        )
        tool_name = se.text(se.get_field(outcome, "tool_name"), 120) or "unknown_tool"
        oid = se.outcome_id(outcome)
        if op_id:
            logical_key = (op_id, version or fingerprint or oid)
        else:
            identity = fingerprint or oid or f"anonymous:{index}"
            logical_key = ("", f"{tool_name}:{version or ''}:{identity}")
        if logical_key in seen:
            continue
        seen.add(logical_key)
        if len(completed) >= se.MAX_COMPLETED_OPERATIONS:
            continue
        completed.append(
            CompletedOperation(
                outcome_id=oid,
                tool_call_id=se.identifier(outcome, "tool_call_id"),
                tool_name=tool_name,
                status=status,
                turn_id=se.text(se.get_field(outcome, "turn_id"), 128),
                operation_fingerprint=fingerprint,
                operation_fingerprint_redacted_args=se.flag(
                    se.get_field(outcome, "operation_fingerprint_redacted_args")
                ),
                operation_id=op_id,
                execution_version=version,
                superseded_by=normalize_operation_metadata_value(
                    se.get_field(outcome, "superseded_by")
                ),
                cache_hit=se.flag(se.get_field(outcome, "cache_hit")),
                deduplicated=se.flag(se.get_field(outcome, "deduplicated")),
            )
        )
    return completed, len(seen)


def resume_execution(state: Any) -> ResumeExecution | None:
    task = se.state_value(state, "task_outcome", {})
    version = normalize_operation_metadata_value(se.get_field(task, "execution_version"))
    if version is None:
        return None
    raw = se.get_field(task, "superseded_execution_versions", [])
    superseded: list[str] = []
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        superseded = list(
            dict.fromkeys(
                norm
                for value in raw
                if (norm := normalize_operation_metadata_value(value)) is not None
            )
        )[:32]
    return ResumeExecution(
        version=version,
        operation_id=normalize_operation_metadata_value(se.get_field(task, "operation_id")),
        superseded_versions=superseded,
    )


def resume_and_policy(thread_id: str, state: Any) -> tuple[ResumePacket, AttentionPolicy]:
    decisions: list[AttentionItem] = []
    ask_items: list[AttentionItem] = []
    notify_open_items: list[AttentionItem] = []
    ask_evidence: list[AttentionEvidence] = []
    notify_evidence: list[AttentionEvidence] = []
    decision_evidence: list[AttentionEvidence] = []
    ask_reasons: dict[str, list[str]] = {}
    notify_reasons: dict[str, list[str]] = {}

    def _add(
        bucket: str,
        source_id: str,
        kind: str,
        status: str,
        label: str,
        *,
        action_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        item = AttentionItem(source_id=source_id, kind=kind, status=status, text=label)
        ev = AttentionEvidence(
            source_id=source_id, kind=kind, thread_id=thread_id, action_id=action_id, run_id=run_id
        )
        if bucket == "ask":
            ask_items.append(item)
            ask_evidence.append(ev)
        elif bucket == "notify":
            notify_open_items.append(item)
            notify_evidence.append(ev)
        else:
            decisions.append(item)
            decision_evidence.append(ev)

    failed_action_ids: list[str] = []
    for action in se.actions(state):
        status = se.status_of(action)
        aid = se.action_id(action) or "branch-action"
        if status in se.FAILURE_STATUSES:
            label = record_text(action, "Branch action failed")
            _add("notify", aid, "branch_action", status, label, action_id=aid)
            failed_action_ids.append(aid)
        elif status in se.PENDING_STATUSES and (
            se.get_field(action, "recommendation_user_visible") is not False
        ):
            fallback = (
                se.text(
                    se.get_field(action, "kind")
                    or se.get_field(action, "action_type")
                    or se.get_field(action, "type"),
                    120,
                )
                or "Branch action requires review"
            )
            _add("ask", aid, "branch_action", status, record_text(action, fallback), action_id=aid)
            ask_reasons.setdefault("branch_action_pending", []).append(aid)

    for index, interrupt in enumerate(se.interrupts(state)):
        iid = se.identifier(interrupt, "interrupt_id", "tool_call_id") or f"interrupt-{index}"
        _add("ask", iid, "interrupt", "pending", "Interrupt requires review")
        ask_reasons.setdefault("interrupt_pending", []).append(iid)

    for kind, source_id, status, rec in se.merge_records(state, thread_id):
        if status in se.DECISION_STATUSES:
            _add("decision", source_id, kind, status, record_text(rec, f"{kind}: {status}"))
        elif status in se.PENDING_STATUSES:
            _add("ask", source_id, kind, status, record_text(rec, f"{kind} requires review"))
            ask_reasons.setdefault(f"{kind}_pending", []).append(source_id)

    handoff = se.get_field(se.state_value(state, "branch_decision_summary", {}), "latest_decision")
    handoff_meta = se.get_field(handoff, "metadata", {})
    handoff_status = str(se.get_field(handoff_meta, "handoff_run_status", "") or "").lower()
    handoff_error = se.text(se.get_field(handoff, "error"), 240)
    if handoff and (
        handoff_status in se.HANDOFF_FAILURE_STATUSES
        or (handoff_error and handoff_status not in se.SUCCESS_STATUSES)
    ):
        run_id = str(se.get_field(handoff_meta, "handoff_run_id") or "")
        sid = run_id or se.identifier(handoff, "decision_id") or f"{thread_id}:handoff"
        label = record_text(handoff, handoff_error or "Branch handoff failed")
        _add(
            "notify", sid, "branch_handoff", handoff_status or "error", label, run_id=run_id or None
        )
        notify_reasons["branch_handoff_failed"] = [sid]

    if failed_action_ids:
        notify_reasons["branch_action_failed"] = failed_action_ids

    task = se.state_value(state, "task_outcome")
    tool_outcomes = se.outcomes(state)
    current = task if task else (tool_outcomes[-1] if tool_outcomes else None)
    if current is not None:
        sid = (
            f"{thread_id}:task-outcome"
            if task
            else se.outcome_id(current) or f"{thread_id}:tool-outcome"
        )
        status = se.status_of(current)
        quiet = se.QUIET_TASK_STATUSES if task else se.QUIET_TOOL_FALLBACK_STATUSES
        reason_code = ""
        if status in se.FAILURE_STATUSES:
            reason_code = "task_outcome_failed"
        elif (
            status in se.DEGRADED_STATUSES
            or se.get_field(current, "degraded_reason")
            or se.get_field(current, "degradation_reason")
        ):
            reason_code = "task_outcome_degraded"
        elif status not in quiet:
            status = status or "unknown"
            reason_code = "task_outcome_unknown"
        if reason_code:
            _add("notify", sid, "task_outcome", status, f"Current task outcome: {status}")
            notify_reasons[reason_code] = [sid]

    open_items = [*ask_items, *notify_open_items][: se.MAX_OPEN_ITEMS]
    thread_ev = AttentionEvidence(source_id=thread_id, kind="thread", thread_id=thread_id)
    evidence = [thread_ev, *ask_evidence, *notify_evidence, *decision_evidence][: se.MAX_EVIDENCE]
    reasons = [
        AttentionReason(code=code, source_ids=source_ids[:16])
        for code, source_ids in [*ask_reasons.items(), *notify_reasons.items()]
    ]
    level = "ask" if ask_reasons else "notify" if notify_reasons else "quiet"
    completed, completed_total = completed_operations(state)
    resume = ResumePacket(
        goal=goal(state),
        decisions=decisions[: se.MAX_DECISIONS],
        open_items=open_items,
        next_action=open_items[0] if open_items else None,
        evidence=evidence,
        completed_operations=completed,
        completed_operations_total=completed_total,
        execution=resume_execution(state),
    )
    return resume, AttentionPolicy(level=level, reasons=reasons[:32])


def build_attention_snapshot(
    *,
    thread_id: str,
    state: Any,
    stored_cursor: AttentionCursor | None,
) -> AttentionSnapshot:
    current = with_reviewed_time(current_cursor(state), stored_cursor, reviewed_at=None)
    resume, policy = resume_and_policy(thread_id, state)
    return AttentionSnapshot(
        thread_id=thread_id,
        policy=policy,
        resume=resume,
        diff=diff(state, stored_cursor),
        current_cursor=current,
    )


__all__ = [
    "build_attention_snapshot",
    "completed_operations",
    "goal",
    "record_text",
    "resume_and_policy",
    "resume_execution",
]

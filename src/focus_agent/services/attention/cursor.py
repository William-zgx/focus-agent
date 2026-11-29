from __future__ import annotations

from typing import Any

from focus_agent.core.attention import AttentionCursor, AttentionDiff, AttentionItem

from .state_extract import (
    DEGRADED_STATUSES,
    FAILURE_STATUSES,
    MAX_ACTIONS,
    MAX_HIGHLIGHTS,
    MAX_OUTCOMES,
    SUCCESS_STATUSES,
    action_id,
    actions,
    get_field,
    last_message_id,
    message_id,
    message_type,
    outcome_id,
    outcomes,
    state_value,
    status_of,
    text,
)


def current_cursor(state: Any) -> AttentionCursor:
    messages = list(state_value(state, "messages", []) or [])
    outcome_ids = list(dict.fromkeys(filter(None, (outcome_id(item) for item in outcomes(state)))))
    action_statuses = {
        aid: status_of(action)
        for action in actions(state)
        if (aid := action_id(action)) and status_of(action)
    }
    return AttentionCursor(
        last_message_id=last_message_id(messages),
        seen_outcome_ids=outcome_ids[-MAX_OUTCOMES:],
        action_statuses=dict(list(action_statuses.items())[-MAX_ACTIONS:]),
    )


def same_frontier(left: AttentionCursor, right: AttentionCursor) -> bool:
    return (
        left.version == right.version
        and left.last_message_id == right.last_message_id
        and set(left.seen_outcome_ids) == set(right.seen_outcome_ids)
        and left.action_statuses == right.action_statuses
    )


def with_reviewed_time(
    current: AttentionCursor,
    stored: AttentionCursor | None,
    *,
    reviewed_at: str | None,
) -> AttentionCursor:
    if stored is not None and same_frontier(current, stored):
        return current.model_copy(update={"reviewed_at": stored.reviewed_at})
    return current.model_copy(update={"reviewed_at": reviewed_at})


def merge_review_cursor(
    state: Any,
    presented: AttentionCursor,
    stored: AttentionCursor | None,
    *,
    reviewed_at: str,
) -> AttentionCursor:
    state_outcome_ids = list(
        dict.fromkeys(filter(None, (outcome_id(item) for item in outcomes(state))))
    )
    state_outcome_set = set(state_outcome_ids)
    stored_outcomes = stored.seen_outcome_ids if stored is not None else []
    combined_outcomes = list(dict.fromkeys([*stored_outcomes, *presented.seen_outcome_ids]))
    outside_outcomes = [oid for oid in combined_outcomes if oid not in state_outcome_set]
    seen_outcome_set = set(combined_outcomes)
    in_state_outcomes = [oid for oid in state_outcome_ids if oid in seen_outcome_set]
    seen_outcome_ids = [*outside_outcomes, *in_state_outcomes][-MAX_OUTCOMES:]

    current_actions = {
        aid: status_of(action) for action in actions(state) if (aid := action_id(action))
    }
    stored_actions = stored.action_statuses if stored is not None else {}
    ordered_action_ids = list(dict.fromkeys([*stored_actions, *presented.action_statuses]))
    outside_action_ids = [aid for aid in ordered_action_ids if aid not in current_actions]
    in_state_action_ids = [
        aid for aid in current_actions if aid in stored_actions or aid in presented.action_statuses
    ]
    action_statuses: dict[str, str] = {}
    for aid in [*outside_action_ids, *in_state_action_ids]:
        presented_status = presented.action_statuses.get(aid)
        stored_status = stored_actions.get(aid)
        current_status = current_actions.get(aid)
        if stored_status == presented_status or (
            stored_status is not None and current_status == stored_status
        ):
            status = stored_status
        elif presented_status is not None and current_status == presented_status:
            status = presented_status
        else:
            status = stored_status or presented_status
        if status:
            action_statuses[aid] = status

    resolved_last_message_id = presented.last_message_id
    if stored is not None:
        message_ids = [
            resolved
            for message in list(state_value(state, "messages", []) or [])
            if (resolved := message_id(message))
        ]
        positions = {resolved: index for index, resolved in enumerate(message_ids)}
        if positions.get(stored.last_message_id or "", -1) > positions.get(
            presented.last_message_id or "", -1
        ):
            resolved_last_message_id = stored.last_message_id

    merged = presented.model_copy(
        update={
            "last_message_id": resolved_last_message_id,
            "seen_outcome_ids": seen_outcome_ids,
            "action_statuses": dict(list(action_statuses.items())[-MAX_ACTIONS:]),
        }
    )
    return with_reviewed_time(merged, stored, reviewed_at=reviewed_at)


def message_diff(
    messages: list[Any],
    stored: AttentionCursor,
) -> tuple[bool, int, list[Any]]:
    frontier = stored.last_message_id
    if not frontier:
        identified = [message for message in messages if message_id(message)]
        return False, len(identified), identified
    for index in range(len(messages) - 1, -1, -1):
        if message_id(messages[index]) == frontier:
            new_messages = [message for message in messages[index + 1 :] if message_id(message)]
            return False, len(new_messages), new_messages
    return True, 0, []


def _outcome_highlight(outcome: Any) -> AttentionItem:
    status = status_of(outcome)
    tool_name = text(
        get_field(outcome, "tool_name") or get_field(outcome, "tool") or get_field(outcome, "name"),
        120,
    )
    label = f"Tool {tool_name}" if tool_name else "Tool outcome"
    return AttentionItem(
        source_id=outcome_id(outcome),
        kind="tool_outcome",
        status=status,
        text=text(f"{label}: {status or 'unknown'}"),
    )


def diff(state: Any, stored: AttentionCursor | None) -> AttentionDiff:
    if stored is None:
        return AttentionDiff(first_visit=True)

    messages = list(state_value(state, "messages", []) or [])
    frontier_missing, message_count, new_messages = message_diff(messages, stored)
    seen_outcomes = set(stored.seen_outcome_ids)
    current_outcomes = outcomes(state)[-MAX_OUTCOMES:]
    new_outcomes = [
        outcome
        for outcome in current_outcomes
        if (oid := outcome_id(outcome)) and oid not in seen_outcomes
    ]
    unique_outcomes: dict[str, Any] = {}
    for outcome in new_outcomes:
        unique_outcomes[outcome_id(outcome)] = outcome
    new_outcomes = list(unique_outcomes.values())
    failed_count = sum(status_of(outcome) in FAILURE_STATUSES for outcome in new_outcomes)

    transitions: list[tuple[Any, str]] = []
    current_actions = actions(state)[-MAX_ACTIONS:]
    for action in current_actions:
        aid = action_id(action)
        status = status_of(action)
        if not aid or not status:
            continue
        previous = stored.action_statuses.get(aid)
        if previous != status:
            transitions.append((action, previous or ""))

    final_messages = [
        message
        for message in new_messages
        if message_type(message) in {"ai", "assistant"}
        and not get_field(message, "tool_calls")
        and text(get_field(message, "content"))
        and message_id(message)
    ]
    message_highlights = [
        AttentionItem(
            source_id=message_id(message),
            kind="message",
            status="final",
            text=text(get_field(message, "content")),
        )
        for message in final_messages
    ]
    failed_highlights = [
        _outcome_highlight(outcome)
        for outcome in new_outcomes
        if status_of(outcome) in FAILURE_STATUSES | DEGRADED_STATUSES
    ]
    other_outcome_highlights = [
        _outcome_highlight(outcome)
        for outcome in new_outcomes
        if status_of(outcome) in SUCCESS_STATUSES
    ]
    action_highlights = [
        AttentionItem(
            source_id=action_id(action),
            kind="branch_action",
            status=status_of(action),
            previous_status=previous or None,
            text=text(f"Branch action: {previous or 'new'} -> {status_of(action)}"),
        )
        for action, previous in transitions
    ]
    highlights = (
        action_highlights + failed_highlights + other_outcome_highlights + message_highlights
    )[:MAX_HIGHLIGHTS]
    return AttentionDiff(
        first_visit=False,
        frontier_missing=frontier_missing,
        new_message_count=message_count,
        new_outcome_count=len(new_outcomes),
        new_failed_outcome_count=failed_count,
        action_transition_count=len(transitions),
        highlights=highlights,
    )


__all__ = [
    "current_cursor",
    "diff",
    "merge_review_cursor",
    "message_diff",
    "same_frontier",
    "with_reviewed_time",
]

from __future__ import annotations

from datetime import UTC, datetime
from threading import Lock
from typing import Any

from pydantic import ValidationError

from focus_agent.core.attention import AttentionCursor, AttentionSnapshot
from focus_agent.storage.namespaces import attention_cursor_namespace

from .cursor import merge_review_cursor, same_frontier
from .projection import build_attention_snapshot
from .state_extract import (
    action_id,
    actions,
    get_field,
    message_id,
    outcome_id,
    outcomes,
    state_value,
)

_CURSOR_KEY = "cursor:v1"
_LOCK_STRIPE_COUNT = 64
_REVIEW_LOCK_STRIPES: tuple[Lock, ...] = tuple(Lock() for _ in range(_LOCK_STRIPE_COUNT))


class AttentionReviewConflictError(ValueError):
    """The presented review cursor cannot be applied to the current thread."""


class AttentionService:
    def __init__(self, store: Any):
        self.store = store

    @staticmethod
    def _namespace(tenant_id: str, user_id: str, thread_id: str) -> tuple[str, ...]:
        return attention_cursor_namespace(tenant_id, user_id, thread_id)

    @staticmethod
    def _review_lock(namespace: tuple[str, ...]) -> Lock:
        return _REVIEW_LOCK_STRIPES[hash(namespace) % _LOCK_STRIPE_COUNT]

    def _load(self, tenant_id: str, user_id: str, thread_id: str) -> AttentionCursor | None:
        item = self.store.get(self._namespace(tenant_id, user_id, thread_id), _CURSOR_KEY)
        if item is None:
            return None
        value = get_field(item, "value", item)
        try:
            return AttentionCursor.model_validate(value)
        except (ValidationError, TypeError, ValueError):
            return None

    def get_snapshot(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        state: Any,
    ) -> AttentionSnapshot:
        stored = self._load(tenant_id, user_id, thread_id)
        return build_attention_snapshot(thread_id=thread_id, state=state, stored_cursor=stored)

    def review(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        state: Any,
        presented_cursor: AttentionCursor,
    ) -> AttentionCursor:
        message_ids = {
            resolved
            for message in list(state_value(state, "messages", []) or [])
            if (resolved := message_id(message))
        }
        if presented_cursor.last_message_id and presented_cursor.last_message_id not in message_ids:
            raise AttentionReviewConflictError("The reviewed message frontier no longer exists.")
        outcome_ids = set(filter(None, (outcome_id(item) for item in outcomes(state))))
        if set(presented_cursor.seen_outcome_ids) - outcome_ids:
            raise AttentionReviewConflictError("Some reviewed tool outcomes no longer exist.")
        action_ids = set(filter(None, (action_id(item) for item in actions(state))))
        if set(presented_cursor.action_statuses) - action_ids:
            raise AttentionReviewConflictError("Some reviewed branch actions no longer exist.")

        namespace = self._namespace(tenant_id, user_id, thread_id)
        with self._review_lock(namespace):
            stored = self._load(tenant_id, user_id, thread_id)
            reviewed_at = datetime.now(UTC).isoformat()
            current = merge_review_cursor(
                state,
                presented_cursor,
                stored,
                reviewed_at=reviewed_at,
            )
            if stored is not None and same_frontier(current, stored):
                return stored
            self.store.put(
                namespace,
                _CURSOR_KEY,
                current.model_dump(mode="json"),
            )
            return current


__all__ = ["AttentionReviewConflictError", "AttentionService"]

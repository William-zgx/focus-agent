from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from langgraph.store.memory import InMemoryStore

from focus_agent.engine.local_persistence_store import PersistentSQLiteStore
from focus_agent.services.attention import AttentionReviewConflictError, AttentionService
from focus_agent.storage.namespaces import attention_cursor_namespace


def _state() -> dict:
    return {
        "messages": [
            {"id": "m1", "type": "human", "content": "Investigate cache consistency"},
            {"id": "m2", "type": "ai", "content": "Initial result"},
        ],
        "tool_outcomes": [
            {
                "outcome_id": "outcome-1",
                "tool_name": "workspace_search",
                "status": "succeeded",
            }
        ],
        "branch_actions": [
            {
                "action_id": "action-1",
                "kind": "fork_child_branch",
                "status": "executed",
                "handoff_message": "Check invalidation ordering",
            }
        ],
        "interrupts": [],
        "task_outcome": {"status": "answered"},
    }


def _service(store=None) -> AttentionService:
    return AttentionService(store if store is not None else InMemoryStore())


def _snapshot(service: AttentionService, state: dict, *, user="user", tenant="tenant"):
    return service.get_snapshot(
        tenant_id=tenant,
        user_id=user,
        thread_id="thread",
        state=state,
    )


def _review(service: AttentionService, state: dict, *, user="user", tenant="tenant"):
    presented_cursor = _snapshot(service, state, user=user, tenant=tenant).current_cursor
    return service.review(
        tenant_id=tenant,
        user_id=user,
        thread_id="thread",
        state=state,
        presented_cursor=presented_cursor,
    )


def test_first_visit_is_quiet_and_review_is_idempotent():
    service = _service()
    state = _state()

    first = _snapshot(service, state)
    assert first.diff.first_visit is True
    assert first.diff.new_message_count == 0
    assert first.policy.level == "quiet"
    assert first.resume.goal == "Investigate cache consistency"
    assert first.current_cursor.last_message_id == "m2"

    reviewed = _review(service, state)
    reviewed_again = _review(service, state)
    assert reviewed.reviewed_at is not None
    assert reviewed_again.reviewed_at == reviewed.reviewed_at

    after = _snapshot(service, state)
    assert after.diff.first_visit is False
    assert after.diff.new_message_count == 0
    assert after.current_cursor.reviewed_at == reviewed.reviewed_at


def test_diff_counts_new_work_and_action_transitions_exactly_once():
    service = _service()
    state = _state()
    _review(service, state)

    state["messages"].append({"id": "m3", "type": "ai", "content": "New final answer"})
    state["tool_outcomes"].append(
        {"outcome_id": "outcome-2", "tool_name": "memory_save", "status": "failed"}
    )
    state["branch_actions"][0]["status"] = "pending"

    changed = _snapshot(service, state)
    assert changed.diff.new_message_count == 1
    assert changed.diff.new_outcome_count == 1
    assert changed.diff.new_failed_outcome_count == 1
    assert changed.diff.action_transition_count == 1
    assert changed.policy.level == "ask"
    assert changed.resume.next_action.source_id == "action-1"
    assert any(item.text == "New final answer" for item in changed.diff.highlights)

    _review(service, state)
    reviewed = _snapshot(service, state)
    assert reviewed.diff.new_message_count == 0
    assert reviewed.diff.new_outcome_count == 0
    assert reviewed.diff.action_transition_count == 0


def test_review_acknowledges_only_the_presented_snapshot():
    service = _service()
    state = _state()
    presented = _snapshot(service, state).current_cursor

    state["messages"].append({"id": "m3", "type": "ai", "content": "Arrived later"})
    reviewed = service.review(
        tenant_id="tenant",
        user_id="user",
        thread_id="thread",
        state=state,
        presented_cursor=presented,
    )

    assert reviewed.last_message_id == "m2"
    remaining = _snapshot(service, state)
    assert remaining.diff.new_message_count == 1
    assert remaining.diff.highlights[0].text == "Arrived later"


def test_missing_message_frontier_does_not_fabricate_message_diff():
    service = _service()
    _review(service, _state())
    state = _state()
    state["messages"] = [{"id": "replacement", "type": "ai", "content": "Replacement"}]

    snapshot = _snapshot(service, state)
    assert snapshot.diff.frontier_missing is True
    assert snapshot.diff.new_message_count == 0
    assert snapshot.diff.highlights == []


def test_review_rejects_a_frontier_that_is_not_in_the_current_thread():
    service = _service()
    state = _state()
    presented = _snapshot(service, state).current_cursor.model_copy(
        update={"last_message_id": "not-present"}
    )

    with pytest.raises(AttentionReviewConflictError):
        service.review(
            tenant_id="tenant",
            user_id="user",
            thread_id="thread",
            state=state,
            presented_cursor=presented,
        )


def test_pending_visible_action_outranks_failure_and_audit_only_is_ignored():
    service = _service()
    state = _state()
    state["task_outcome"] = {"status": "failed"}
    state["branch_actions"] = [
        {
            "action_id": "audit-only",
            "kind": "fork_child_branch",
            "status": "pending",
            "recommendation_user_visible": False,
        }
    ]
    assert _snapshot(service, state).policy.level == "notify"

    state["branch_actions"].append(
        {
            "action_id": "needs-review",
            "kind": "fork_child_branch",
            "status": "pending",
            "recommendation_user_visible": True,
            "handoff_message": "Review this option",
        }
    )
    snapshot = _snapshot(service, state)
    assert snapshot.policy.level == "ask"
    assert snapshot.policy.reasons[0].code == "branch_action_pending"
    assert snapshot.policy.reasons[0].source_ids == ["needs-review"]
    assert snapshot.resume.next_action.source_id == "needs-review"


def test_recovered_tool_failure_does_not_create_current_alert():
    service = _service()
    state = _state()
    state["tool_outcomes"].append({"outcome_id": "failed-then-recovered", "status": "failed"})
    assert _snapshot(service, state).policy.level == "quiet"

    state["task_outcome"] = {"status": "answered", "degraded_reason": "fallback"}
    assert _snapshot(service, state).policy.level == "notify"

    state["task_outcome"] = {"status": "failed"}
    snapshot = _snapshot(service, state)
    assert snapshot.policy.level == "notify"
    assert snapshot.resume.next_action.kind == "task_outcome"


def test_failed_branch_action_is_notify_even_with_successful_task_outcome():
    service = _service()
    state = _state()
    state["branch_actions"][0]["status"] = "failed"

    snapshot = _snapshot(service, state)
    assert snapshot.policy.level == "notify"
    assert snapshot.policy.reasons[0].code == "branch_action_failed"
    assert snapshot.resume.next_action.kind == "branch_action"


def test_out_of_order_review_does_not_move_cursor_backwards():
    service = _service()
    state = _state()
    older = _snapshot(service, state).current_cursor
    state["messages"].append({"id": "m3", "type": "ai", "content": "Newer answer"})
    newer = _snapshot(service, state).current_cursor

    service.review(
        tenant_id="tenant",
        user_id="user",
        thread_id="thread",
        state=state,
        presented_cursor=newer,
    )
    service.review(
        tenant_id="tenant",
        user_id="user",
        thread_id="thread",
        state=state,
        presented_cursor=older,
    )

    snapshot = _snapshot(service, state)
    assert snapshot.current_cursor.last_message_id == "m3"
    assert snapshot.diff.new_message_count == 0


def test_merge_decisions_and_pending_merge_are_distinguished():
    service = _service()
    state = _state()
    state["branch_meta"] = {"branch_id": "branch-1", "branch_status": "merged"}
    state["merge_decision"] = {
        "decision_id": "merge-1",
        "approved": True,
        "summary": "Approved cache policy",
    }

    decided = _snapshot(service, state)
    assert decided.resume.decisions[0].text == "Approved cache policy"
    assert decided.policy.level == "quiet"

    state["branch_meta"]["branch_status"] = "awaiting_merge_review"
    state["merge_decision"] = None
    state["merge_proposal"] = {"proposal_id": "merge-1", "summary": "Review cache policy"}
    pending = _snapshot(service, state)
    assert pending.policy.level == "ask"
    assert pending.resume.next_action.text == "Review cache policy"


def test_sqlite_cursor_survives_restart_and_isolates_principal_and_tenant(tmp_path):
    path = tmp_path / "attention.sqlite3"
    store = PersistentSQLiteStore(path)
    try:
        service = _service(store)
        state = _state()
        _review(service, state)
    finally:
        store.close()

    reopened = PersistentSQLiteStore(path)
    try:
        service = _service(reopened)
        assert _snapshot(service, _state()).diff.new_message_count == 0
        assert _snapshot(service, _state(), user="other").diff.first_visit is True
        assert _snapshot(service, _state(), tenant="other").diff.first_visit is True
    finally:
        reopened.close()


def test_branch_goal_and_interrupt_use_authoritative_sources():
    service = _service()
    state = _state()
    state["branch_meta"] = {"fork_brief": {"goal": "Verify the branch goal"}}
    state["interrupts"] = [{"interrupt_id": "approval-1", "tool_name": "workspace_write"}]

    snapshot = _snapshot(service, state)
    assert snapshot.resume.goal == "Verify the branch goal"
    assert snapshot.resume.next_action.source_id == "approval-1"
    assert snapshot.policy.level == "ask"
    assert snapshot.resume.next_action.kind == "interrupt"


def test_attention_namespace_supports_empty_tenant_and_periods_in_sqlite(tmp_path):
    namespace = attention_cursor_namespace("", "john.doe", "thread/with.periods")
    assert all(label and "." not in label for label in namespace)
    store = PersistentSQLiteStore(tmp_path / "attention.sqlite3")
    try:
        service = AttentionService(store)
        state = _state()
        service.review(
            tenant_id="",
            user_id="john.doe",
            thread_id="thread/with.periods",
            state=state,
            presented_cursor=service.get_snapshot(
                tenant_id="",
                user_id="john.doe",
                thread_id="thread/with.periods",
                state=state,
            ).current_cursor,
        )
        after = service.get_snapshot(
            tenant_id="",
            user_id="john.doe",
            thread_id="thread/with.periods",
            state=state,
        )
        assert after.diff.first_visit is False
    finally:
        store.close()


def test_goal_prefers_durable_goal_over_retained_history():
    service = _service()
    state = _state()
    state["active_goal"] = "Durable root goal"
    state["messages"][0]["content"] = "Later retained user message"

    snapshot = _snapshot(service, state)
    assert snapshot.resume.goal == "Durable root goal"


def test_handoff_timeout_is_notify_with_run_evidence():
    service = _service()
    state = _state()
    state["branch_decision_summary"] = {
        "latest_decision": {
            "decision_id": "decision-1",
            "error": "",
            "metadata": {"handoff_run_id": "run-1", "handoff_run_status": "timeout"},
        }
    }

    snapshot = _snapshot(service, state)
    assert snapshot.policy.level == "notify"
    assert snapshot.policy.reasons[0].code == "branch_handoff_failed"
    assert snapshot.policy.reasons[0].source_ids == ["run-1"]
    evidence = next(item for item in snapshot.resume.evidence if item.kind == "branch_handoff")
    assert evidence.run_id == "run-1"


def test_concurrent_reviews_cannot_move_cursor_backwards():
    store = InMemoryStore()
    older_service = AttentionService(store)
    newer_service = AttentionService(store)
    state = _state()
    older = _snapshot(older_service, state).current_cursor
    state["messages"].append({"id": "m3", "type": "ai", "content": "Newer answer"})
    newer = _snapshot(newer_service, state).current_cursor

    def review(service, presented):
        return service.review(
            tenant_id="tenant",
            user_id="user",
            thread_id="thread",
            state=state,
            presented_cursor=presented,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        pool.submit(review, newer_service, newer)
        pool.submit(review, older_service, older)

    snapshot = _snapshot(older_service, state)
    assert snapshot.current_cursor.last_message_id == "m3"
    assert snapshot.diff.new_message_count == 0


def test_action_status_cursor_is_bounded():
    service = _service()
    state = _state()
    state["branch_actions"] = [
        {"action_id": f"action-{index}", "status": "executed"} for index in range(513)
    ]

    reviewed = _review(service, state)
    assert len(reviewed.action_statuses) == 512


def test_cursor_merge_past_512_outcomes_does_not_loop_or_regress():
    service = _service()
    state = _state()
    state["tool_outcomes"] = [
        {"outcome_id": f"o-{index}", "tool_name": "search", "status": "succeeded"}
        for index in range(512)
    ]
    _review(service, state)
    assert _snapshot(service, state).diff.new_outcome_count == 0

    older = _snapshot(service, state).current_cursor
    state["tool_outcomes"].append(
        {"outcome_id": "o-512", "tool_name": "search", "status": "succeeded"}
    )
    before_review = _snapshot(service, state)
    assert before_review.diff.new_outcome_count == 1

    reviewed = _review(service, state)
    assert len(reviewed.seen_outcome_ids) == 512
    assert reviewed.seen_outcome_ids[0] == "o-1"
    assert reviewed.seen_outcome_ids[-1] == "o-512"

    after_review = _snapshot(service, state)
    assert after_review.diff.new_outcome_count == 0
    assert after_review.current_cursor.reviewed_at == reviewed.reviewed_at

    # Stale out-of-order review past 512 outcomes must not evict o-1 or loop.
    stale_merged = service.review(
        tenant_id="tenant",
        user_id="user",
        thread_id="thread",
        state=state,
        presented_cursor=older,
    )
    assert stale_merged.seen_outcome_ids == reviewed.seen_outcome_ids
    assert _snapshot(service, state).diff.new_outcome_count == 0


def test_first_review_deduplicates_outcomes_and_reordered_frontier_keeps_reviewed_at():
    from focus_agent.core.attention import AttentionCursor

    service = _service()
    state = _state()
    state["tool_outcomes"] = [
        {"outcome_id": "o-1", "status": "succeeded"},
        {"outcome_id": "o-2", "status": "succeeded"},
    ]
    reviewed = service.review(
        tenant_id="tenant",
        user_id="user",
        thread_id="thread",
        state=state,
        presented_cursor=AttentionCursor(
            last_message_id="m2",
            seen_outcome_ids=["o-2", "o-1", "o-2"],
            action_statuses={"action-1": "executed"},
        ),
    )
    assert reviewed.seen_outcome_ids == ["o-1", "o-2"]
    assert _snapshot(service, state).current_cursor.reviewed_at == reviewed.reviewed_at


def test_action_eviction_past_512_is_deterministic_and_preserves_newest():
    service = _service()
    state = _state()
    state["branch_actions"] = [
        {"action_id": f"action-{index}", "status": "executed"} for index in range(512)
    ]
    _review(service, state)

    state["branch_actions"].append({"action_id": "action-512", "status": "pending"})
    reviewed = _review(service, state)
    assert list(reviewed.action_statuses)[0] == "action-1"
    assert list(reviewed.action_statuses)[-1] == "action-512"
    assert reviewed.action_statuses["action-512"] == "pending"
    assert _snapshot(service, state).diff.action_transition_count == 0


def test_awaiting_merge_review_outranks_stale_rejected_merge_decision():
    from copy import deepcopy
    from types import SimpleNamespace

    from focus_agent.core.branching import (
        BranchRecord,
        BranchRole,
        BranchStatus,
        MergeProposal,
    )
    from focus_agent.services.branches.merge import BranchMergeCoordinator

    service = _service()
    state = _state()
    state["branch_meta"] = {"branch_id": "branch-1", "branch_status": "awaiting_merge_review"}
    state["merge_decision"] = {"approved": False, "rationale": "Old rejection"}
    state["merge_proposal"] = {"proposal_id": "merge-2", "summary": "Revised merge proposal"}

    snapshot = _snapshot(service, state)
    assert snapshot.policy.level == "ask"
    assert snapshot.policy.reasons[0].code == "proposal_pending"
    assert snapshot.resume.next_action is not None
    assert snapshot.resume.next_action.kind == "proposal"
    assert snapshot.resume.next_action.text == "Revised merge proposal"

    # Also verify MergeDecision.rationale surfaces when the branch IS merged.
    state["branch_meta"]["branch_status"] = "merged"
    state["merge_decision"] = {"approved": True, "rationale": "Adopted benchmark findings"}
    merged_snapshot = _snapshot(service, state)
    assert merged_snapshot.resume.decisions[0].text == "Adopted benchmark findings"

    # Verify BranchMergeCoordinator.prepare_merge_proposal clears merge_decision in graph state.
    record = BranchRecord(
        branch_id="branch-1",
        root_thread_id="root-1",
        parent_thread_id="root-1",
        child_thread_id="child-1",
        return_thread_id="root-1",
        owner_user_id="user-1",
        branch_name="Retry branch",
        branch_role=BranchRole.DEEP_DIVE,
        branch_depth=1,
        branch_status=BranchStatus.DISCARDED,
    )
    updates: list[dict] = []

    class _FakeGraph:
        def get_state(self, _cfg):
            return SimpleNamespace(
                values={
                    "branch_meta": {"branch_status": "discarded"},
                    "merge_decision": {"approved": False, "rationale": "stale"},
                }
            )

        def update_state(self, _cfg, payload, **_kwargs):
            updates.append(deepcopy(payload))

    class _FakeRepo:
        def __init__(self):
            self.rec = record

        def update_status(self, _branch_id, status):
            self.rec = self.rec.model_copy(update={"branch_status": status})

        def get(self, _branch_id):
            return self.rec

        def save_merge_proposal(self, _branch_id, _proposal):
            pass

    fake_branch_service = SimpleNamespace(
        graph=_FakeGraph(),
        repo=_FakeRepo(),
        proposal_model=None,
        proposal_generator=lambda *_args, **_kwargs: MergeProposal(summary="Fresh proposal"),
        _require_child_branch_record=lambda **_kwargs: record,
        _ensure_branch_not_merged=lambda _rec: None,
        _persist_branch_findings_to_branch_memory=lambda **_kwargs: [],
        _branch_meta_payload_from_record=lambda rec, existing_meta=None: {
            **(existing_meta or {}),
            "branch_status": rec.branch_status.value,
        },
    )
    BranchMergeCoordinator(fake_branch_service).prepare_merge_proposal(
        child_thread_id="child-1", user_id="user-1"
    )
    assert updates[-1]["merge_decision"] is None
    assert updates[-1]["merge_proposal"]["summary"] == "Fresh proposal"


def test_degradation_reason_triggers_notify_and_skipped_tool_fallback_is_quiet():
    service = _service()
    state = _state()
    state["task_outcome"] = {"status": "answered", "degradation_reason": "partial evidence"}
    degraded = _snapshot(service, state)
    assert degraded.policy.level == "notify"
    assert degraded.policy.reasons[0].code == "task_outcome_degraded"

    skipped_state = _state()
    skipped_state["task_outcome"] = None
    skipped_state["tool_outcomes"] = [{"outcome_id": "skip-1", "status": "skipped"}]
    skipped = _snapshot(service, skipped_state)
    assert skipped.policy.level == "quiet"


@pytest.mark.parametrize("handoff_status", ["interrupted", "reconciliation_required"])
def test_branch_handoff_interrupted_and_reconciliation_required_notify(handoff_status):
    service = _service()
    state = _state()
    state["branch_decision_summary"] = {
        "latest_decision": {
            "decision_id": "decision-1",
            "error": "",
            "metadata": {"handoff_run_id": "run-9", "handoff_run_status": handoff_status},
        }
    }
    snapshot = _snapshot(service, state)
    assert snapshot.policy.level == "notify"
    assert snapshot.policy.reasons[0].code == "branch_handoff_failed"
    assert snapshot.resume.next_action is not None
    assert snapshot.resume.next_action.status == handoff_status


def test_single_dict_and_langgraph_interrupt_objects_are_unwrapped():
    from types import SimpleNamespace

    service = _service()
    single_dict_state = _state()
    single_dict_state["interrupts"] = {"interrupt_id": "single-int-1", "tool_name": "apply_patch"}
    snap1 = _snapshot(service, single_dict_state)
    assert snap1.policy.level == "ask"
    assert snap1.resume.next_action is not None
    assert snap1.resume.next_action.source_id == "single-int-1"

    wrapped_state = _state()
    wrapped_state["__interrupt__"] = [SimpleNamespace(value={"tool_call_id": "tc-wrapped-1"})]
    snap2 = _snapshot(service, wrapped_state)
    assert snap2.policy.level == "ask"
    assert snap2.resume.next_action is not None
    assert snap2.resume.next_action.source_id == "tc-wrapped-1"


def test_messages_without_ids_do_not_loop_with_positive_new_message_count():
    service = _service()
    idless_state = _state()
    idless_state["messages"] = [
        {"type": "human", "content": "No id user"},
        {"type": "ai", "content": "No id assistant"},
    ]
    _review(service, idless_state)
    after = _snapshot(service, idless_state)
    assert after.diff.first_visit is False
    assert after.diff.new_message_count == 0

    mixed_state = _state()
    mixed_state["messages"].append({"type": "ai", "content": "Trailing idless"})
    _review(service, mixed_state)
    assert _snapshot(service, mixed_state).diff.new_message_count == 0


def test_ask_items_and_evidence_outrank_large_batches_of_failed_actions():
    service = _service()
    state = _state()
    state["branch_actions"] = [
        {"action_id": f"failed-{index}", "status": "failed"} for index in range(70)
    ]
    state["interrupts"] = [{"interrupt_id": "urgent-approval"}]

    snapshot = _snapshot(service, state)
    assert snapshot.policy.level == "ask"
    assert snapshot.resume.open_items[0].source_id == "urgent-approval"
    assert any(item.source_id == "urgent-approval" for item in snapshot.resume.evidence)


def test_goal_falls_back_to_task_outcome_user_goal_before_messages():
    service = _service()
    state = _state()
    state["task_outcome"] = {"status": "answered", "user_goal": "Original durable user goal"}
    state["messages"] = [{"id": "m200", "type": "human", "content": "Later truncated message"}]

    snapshot = _snapshot(service, state)
    assert snapshot.resume.goal == "Original durable user goal"

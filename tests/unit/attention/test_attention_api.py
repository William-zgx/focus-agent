from __future__ import annotations

import pytest
from langgraph.store.memory import InMemoryStore

from tests.test_auth_ownership import _auth_header, _build_client


def test_attention_api_review_is_persistent_and_scoped(monkeypatch, tmp_path):
    client, settings = _build_client(monkeypatch, tmp_path)
    client.app.state.runtime.store = InMemoryStore()
    owner_headers = _auth_header(settings, user_id="owner-1", tenant_id="tenant-a")

    first = client.get("/v1/threads/root-1/attention", headers=owner_headers)
    assert first.status_code == 200
    assert first.json()["thread_id"] == "root-1"
    assert first.json()["diff"]["first_visit"] is True
    assert first.json()["policy"]["level"] == "quiet"

    reviewed = client.post(
        "/v1/threads/root-1/attention/reviewed",
        headers=owner_headers,
        json={"cursor": first.json()["current_cursor"]},
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["reviewed_at"] is not None

    after = client.get("/v1/threads/root-1/attention", headers=owner_headers)
    assert after.status_code == 200
    assert after.json()["diff"]["first_visit"] is False
    assert after.json()["current_cursor"]["reviewed_at"] == reviewed.json()["reviewed_at"]

    other_tenant = _auth_header(settings, user_id="owner-1", tenant_id="tenant-b")
    isolated = client.get("/v1/threads/root-1/attention", headers=other_tenant)
    assert isolated.status_code == 200
    assert isolated.json()["diff"]["first_visit"] is True


def test_attention_api_reuses_thread_ownership(monkeypatch, tmp_path):
    client, settings = _build_client(monkeypatch, tmp_path)
    client.app.state.runtime.store = InMemoryStore()
    intruder_headers = _auth_header(settings, user_id="intruder-1", tenant_id="tenant-a")

    read = client.get("/v1/threads/root-1/attention", headers=intruder_headers)
    review = client.post(
        "/v1/threads/root-1/attention/reviewed",
        headers=intruder_headers,
        json={
            "cursor": {
                "version": 1,
                "last_message_id": None,
                "seen_outcome_ids": [],
                "action_statuses": {},
            }
        },
    )

    assert read.status_code == 403
    assert review.status_code == 403


def test_attention_review_rejects_a_missing_presented_frontier(monkeypatch, tmp_path):
    client, settings = _build_client(monkeypatch, tmp_path)
    client.app.state.runtime.store = InMemoryStore()
    owner_headers = _auth_header(settings, user_id="owner-1", tenant_id="tenant-a")

    response = client.post(
        "/v1/threads/root-1/attention/reviewed",
        headers=owner_headers,
        json={
            "cursor": {
                "version": 1,
                "last_message_id": "missing-message",
                "seen_outcome_ids": [],
                "action_statuses": {},
            }
        },
    )

    assert response.status_code == 409
    assert "no longer exists" in response.json()["message"]


@pytest.mark.parametrize("tenant_id", [None, "t.a"])
def test_attention_review_accepts_missing_tenant_and_periods(monkeypatch, tmp_path, tenant_id):
    client, settings = _build_client(monkeypatch, tmp_path)
    client.app.state.runtime.store = InMemoryStore()
    owner_headers = _auth_header(settings, user_id="owner-1", tenant_id=tenant_id)
    first = client.get("/v1/threads/root-1/attention", headers=owner_headers)
    assert first.status_code == 200

    reviewed = client.post(
        "/v1/threads/root-1/attention/reviewed",
        headers=owner_headers,
        json={"cursor": first.json()["current_cursor"]},
    )
    assert reviewed.status_code == 200

    after = client.get("/v1/threads/root-1/attention", headers=owner_headers)
    assert after.status_code == 200
    assert after.json()["diff"]["first_visit"] is False


def test_attention_api_propagates_durable_active_goal_without_altering_thread_state_contract(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from focus_agent.services.chat.service import ChatService

    client, settings = _build_client(monkeypatch, tmp_path)
    client.app.state.runtime.store = InMemoryStore()
    owner_headers = _auth_header(settings, user_id="owner-1", tenant_id="tenant-a")

    base_chat = client.app.state.chat_service

    def _attention_state(*, thread_id: str, user_id: str, request_id: str | None = None):
        payload = base_chat.get_thread_state(
            thread_id=thread_id, user_id=user_id, request_id=request_id
        )
        return {
            **payload,
            "active_goal": "Durable thread goal",
            "task_brief": "Fallback brief",
            "messages": [{"id": "m99", "type": "human", "content": "Recent truncated message"}],
        }

    base_chat.get_thread_attention_state = _attention_state

    response = client.get("/v1/threads/root-1/attention", headers=owner_headers)
    assert response.status_code == 200
    assert response.json()["resume"]["goal"] == "Durable thread goal"

    # Verify ChatService.get_thread_attention_state enriches checkpoint values while
    # ChatService.get_thread_state keeps the exact public ThreadStateResponse keys.
    service = object.__new__(ChatService)
    service.runtime = SimpleNamespace(settings=settings)
    checkpoint_values = {
        "active_goal": "Checkpoint active goal",
        "task_brief": "Checkpoint task brief",
        "messages": [],
    }
    service._safe_snapshot = lambda thread_id, strict=False: SimpleNamespace(
        values=checkpoint_values, interrupts=[]
    )
    service._snapshot_values = lambda snap: dict(snap.values)
    service._snapshot_interrupts = lambda snap: list(snap.interrupts)
    service._context_for_thread = lambda *, thread_id, user_id, values=None: (
        SimpleNamespace(root_thread_id=thread_id),
        None,
        values,
    )
    service._response_payload = lambda **kwargs: {
        "thread_id": kwargs["thread_id"],
        "messages": [],
    }

    public_state = service.get_thread_state(thread_id="root-1", user_id="owner-1")
    attention_state = service.get_thread_attention_state(thread_id="root-1", user_id="owner-1")

    assert "active_goal" not in public_state
    assert "task_brief" not in public_state
    assert attention_state["active_goal"] == "Checkpoint active goal"
    assert attention_state["task_brief"] == "Checkpoint task brief"

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from focus_agent.capabilities.default_tool_modules.memory import (
    _forget_memory,
    build_memory_save_tool,
)
from focus_agent.memory.models import (
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemoryVisibility,
    MemoryWriteRequest,
)
from focus_agent.memory.service import MemoryService
from focus_agent.retrieval import InMemoryRetrievalIndex, RetrievalDocument
from focus_agent.storage.namespaces import project_memory_namespace
from tests.test_memory_service import _FakeMemoryRepository


@pytest.mark.parametrize(
    ("reason", "expected_status"),
    [
        ("inactive_memory", "pending"),
        ("empty_text", "pending"),
        ("embedding_repository_unavailable", "pending"),
        ("content_hash_match", "ready"),
    ],
)
def test_memory_service_only_marks_ready_on_written_or_content_hash_match(
    monkeypatch, reason: str, expected_status: str
):
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")
    repo = _FakeMemoryRepository()

    class _SkippedEmbeddingService:
        provider = type("Provider", (), {"model_id": "test-model"})()

        def ensure_embedding(self, _record: MemoryRecord) -> dict[str, str]:
            return {"status": "skipped", "reason": reason}

    service = MemoryService(repository=repo, embedding_service=_SkippedEmbeddingService())
    decision = service.upsert_request(
        MemoryWriteRequest(
            kind=MemoryKind.PROJECT_FACT,
            scope=MemoryScope.PROJECT,
            visibility=MemoryVisibility.SHARED,
            namespace=project_memory_namespace("project-1"),
            content="Project deploys from release branch.",
            summary="Deploys from release branch",
            root_thread_id="root-1",
        )
    )

    assert decision.memory_id is not None
    assert repo.records[decision.memory_id].embedding_status == expected_status


def test_memory_tools_pass_retrieval_index_on_forget_and_save(monkeypatch):
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")
    repo = _FakeMemoryRepository()
    index = InMemoryRetrievalIndex()
    context = SimpleNamespace(
        retrieval_index=index,
        memory_embedding_service=None,
        emit_tool_event=lambda **_kwargs: None,
        get_current_thread_id=lambda: "root-1",
    )
    save_tool = build_memory_save_tool(context, store=None, memory_repository=repo)
    saved = json.loads(
        save_tool.invoke(
            {
                "content": "Project uses Postgres.",
                "kind": "project_fact",
                "scope": "project",
                "project_id": "project-1",
                "user_id": "user-1",
                "root_thread_id": "root-1",
            }
        )
    )
    memory_id = saved["memory_id"]
    namespace = tuple(saved["namespace"])
    index.upsert(
        RetrievalDocument(
            collection="focus_memory",
            doc_id=f"memory:{memory_id}",
            source_id=memory_id,
            text="Project uses Postgres.",
            fields={"namespace": namespace, "status": "active"},
        )
    )

    deleted_ns = _forget_memory(
        context,
        store=None,
        memory_repository=repo,
        memory_id=memory_id,
        namespaces=[namespace],
    )

    assert deleted_ns == namespace
    assert index.search(collection="focus_memory", query="Postgres", limit=5, filters={}) == []

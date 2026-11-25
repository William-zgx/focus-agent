from __future__ import annotations

from datetime import datetime

import pytest

from focus_agent.core.request_context import RequestContext
from focus_agent.memory.dedupe import merge_duplicate_records
from focus_agent.memory.embedding_worker import MemoryEmbeddingWorker
from focus_agent.memory.models import (
    MemoryAuditEvent,
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemoryStatus,
    MemoryVisibility,
    MemoryWriteDecisionStatus,
    MemoryWriteRequest,
)
from focus_agent.memory.service import MemoryService, _redact_sensitive_text
from focus_agent.retrieval import InMemoryRetrievalIndex, RetrievalDocument
from focus_agent.services.background_work import (
    BackgroundJobHandlerRegistry,
    DurableBackgroundWorker,
    register_default_background_job_handlers,
)
from focus_agent.services.coordination import BackgroundJobSpec, InMemoryBackgroundJobDeduperBackend
from focus_agent.storage.namespaces import project_memory_namespace


@pytest.mark.parametrize(
    ("family", "sample"),
    [
        ("github_pat", "token ghp_1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
        ("github_pat", "token gho_1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
        ("github_pat", "token ghu_1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
        ("aws_access_key", "aws key AKIA1234567890ABCDEF"),
        ("aws_access_key", "credential AKIAABCDEFGHIJKLMNOP"),
        ("jwt", "jwt eyJabc.DEF-ghi_123.JKL456_mno"),
        ("jwt", "bearer eyJ0eXAiOiJKV1Qi.XyZ_123-abc.signature_456"),
        ("password_url", "remote https://alice:hunter2@example.com/repo.git"),
        ("password_url", "mirror http://build:super-secret@git.example.test/path"),
    ],
)
def test_extended_sensitive_patterns_are_redacted(family: str, sample: str) -> None:
    redacted = _redact_sensitive_text(sample)

    assert "[redacted]" in redacted, family
    assert sample.split()[-1] not in redacted


def test_sensitive_memory_is_tagged_audited_and_not_embedded(monkeypatch) -> None:
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")
    repo = _FakeMemoryRepository()
    embedding_service = _RecordingEmbeddingService()
    service = MemoryService(repository=repo, embedding_service=embedding_service)

    [memory_id] = service.write_records(
        [
            MemoryWriteRequest(
                kind=MemoryKind.PROJECT_FACT,
                scope=MemoryScope.PROJECT,
                visibility=MemoryVisibility.SHARED,
                namespace=project_memory_namespace("project-1"),
                content="Deploy key is AKIA1234567890ABCDEF",
                summary="Deploy key",
                importance=0.8,
                semantic_key="deploy-key",
            )
        ]
    )

    record = repo.records[memory_id]
    assert "redacted" in record.tags
    assert record.embedding_status == "failed"
    assert embedding_service.calls == []
    assert any(event.action == "redact_sensitive_content" for event in repo.audit_events)


def test_memory_embedding_worker_sets_ready_on_success() -> None:
    repo = _FakeMemoryRepository()
    record = _memory_record("memory-ready")
    repo.upsert_record(record)
    service = _RecordingEmbeddingService(result={"status": "written"})
    worker = MemoryEmbeddingWorker(repository=repo, embedding_service=service)

    worker.process_payload(memory_id=record.memory_id, namespace=record.namespace)

    assert service.calls == [record.memory_id]
    assert repo.records[record.memory_id].embedding_status == "ready"


def test_memory_embedding_worker_marks_failed_only_after_third_durable_failure() -> None:
    repo = _FakeMemoryRepository()
    record = _memory_record("memory-failed")
    repo.upsert_record(record)
    embedding_service = _FailingEmbeddingService()
    registry = BackgroundJobHandlerRegistry()
    register_default_background_job_handlers(
        registry,
        memory_embedding_service=embedding_service,
        memory_repository=repo,
    )
    backend = InMemoryBackgroundJobDeduperBackend(retry_base_delay_seconds=0.0)
    worker = DurableBackgroundWorker(name="memory-test", job_backend=backend, handlers=registry)

    assert backend.enqueue_job(
        BackgroundJobSpec(
            kind="memory_embedding",
            key=f"memory:memory_embedding:{record.memory_id}",
            payload={"memory_id": record.memory_id, "namespace": list(record.namespace)},
            max_attempts=3,
            dedupe_policy="replace",
        )
    )
    assert worker.run_once()
    assert repo.records[record.memory_id].embedding_status == "pending"
    assert worker.run_once()
    assert repo.records[record.memory_id].embedding_status == "pending"
    assert worker.run_once()

    assert repo.records[record.memory_id].embedding_status == "failed"
    assert embedding_service.calls == [record.memory_id, record.memory_id, record.memory_id]
    assert any(event.action == "embedding_failed" for event in repo.audit_events)


def test_secret_straddling_truncation_boundaries_is_redacted_before_slicing(monkeypatch) -> None:
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")
    repo = _FakeMemoryRepository()
    service = MemoryService(repository=repo)
    secret_240 = "sk-STRADDLE240SECRET1234"
    secret_160 = "sk-STRADDLE160SECRET1234"
    content_240 = ("x" * 234) + " " + secret_240 + " trailing"
    content_160 = ("y" * 154) + " " + secret_160 + " trailing"

    d240 = service.upsert_request(
        MemoryWriteRequest(
            kind=MemoryKind.PROJECT_FACT,
            scope=MemoryScope.PROJECT,
            visibility=MemoryVisibility.SHARED,
            namespace=project_memory_namespace("project-1"),
            content=content_240,
            summary="",
            importance=0.8,
            semantic_key="boundary-240",
        )
    )
    d160 = service.upsert_request(
        MemoryWriteRequest(
            kind=MemoryKind.PROJECT_FACT,
            scope=MemoryScope.PROJECT,
            visibility=MemoryVisibility.SHARED,
            namespace=project_memory_namespace("project-1"),
            content=content_160,
            summary="",
            importance=0.8,
            semantic_key="boundary-160",
        )
    )

    rec_240 = repo.records[d240.memory_id or ""]
    assert "sk-STR" not in rec_240.summary
    assert "sk-STR" not in rec_240.content
    assert "redacted" in rec_240.tags
    assert "sk-STR" not in str(d160.redacted_payload.get("summary", ""))
    assert "sk-STR" not in d160.summary
    assert all("sk-STR" not in str(event.data) for event in repo.audit_events)


def test_policy_skipped_record_redacts_summary_before_truncation() -> None:
    class _RejectPolicy:
        def should_persist(self, **_kwargs) -> bool:
            return False

    repo = _FakeMemoryRepository()
    service = MemoryService(repository=repo, policy=_RejectPolicy())
    secret_80 = "sk-POLICY80SECRET123456"
    content = ("a" * 74) + " " + secret_80 + " end"

    outcome = service.persist_records(
        [
            MemoryWriteRequest(
                kind=MemoryKind.PROJECT_FACT,
                scope=MemoryScope.PROJECT,
                visibility=MemoryVisibility.SHARED,
                namespace=project_memory_namespace("project-1"),
                content=content,
                summary="",
                importance=0.8,
            )
        ],
        context=RequestContext(user_id="user-1", root_thread_id="root-1", project_id="project-1"),
        state={},
    )

    assert "sk-PO" not in outcome["skipped"][0]["summary"]
    assert "sk-PO" not in outcome["decisions"][0]["summary"]
    assert "sk-PO" not in str(outcome["decisions"][0]["redacted_payload"])
    assert "sk-PO" not in str(repo.audit_events[0].data)


def test_redacted_update_purges_prior_embeddings_in_service_and_worker(monkeypatch) -> None:
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")
    repo = _FakeMemoryRepository()
    index = InMemoryRetrievalIndex()
    embedding_service = _RecordingEmbeddingService(result={"status": "written"})
    service = MemoryService(
        repository=repo,
        embedding_service=embedding_service,
        retrieval_index=index,
    )

    first = service.upsert_request(
        MemoryWriteRequest(
            kind=MemoryKind.PROJECT_FACT,
            scope=MemoryScope.PROJECT,
            visibility=MemoryVisibility.SHARED,
            namespace=project_memory_namespace("project-1"),
            content="Project deploys from main branch.",
            summary="Deploys from main branch",
            importance=0.6,
            semantic_key="deploy-rule",
        )
    )
    assert first.memory_id is not None
    index.upsert(
        RetrievalDocument(
            collection="focus_memory",
            doc_id=f"memory:{first.memory_id}",
            source_id=first.memory_id,
            text="Project deploys from main branch.",
            fields={"namespace": project_memory_namespace("project-1"), "status": "active"},
        )
    )

    merged = service.upsert_request(
        MemoryWriteRequest(
            kind=MemoryKind.PROJECT_FACT,
            scope=MemoryScope.PROJECT,
            visibility=MemoryVisibility.SHARED,
            namespace=project_memory_namespace("project-1"),
            content="Project deploys with AKIA1234567890ABCDEF from main branch.",
            summary="Deploys with AKIA1234567890ABCDEF",
            importance=0.9,
            semantic_key="deploy-rule",
        )
    )

    assert merged.status == MemoryWriteDecisionStatus.MERGED
    assert merged.memory_id == first.memory_id
    assert repo.deleted_embedding_ids == [first.memory_id]
    assert repo.records[first.memory_id].embedding_status == "failed"
    assert index.search(collection="focus_memory", query="main branch", limit=5, filters={}) == []

    # Worker path also purges prior embeddings & retrieval doc on redacted records
    index.upsert(
        RetrievalDocument(
            collection="focus_memory",
            doc_id=f"memory:{first.memory_id}",
            source_id=first.memory_id,
            text="stale pre-redaction text",
            fields={"namespace": project_memory_namespace("project-1"), "status": "active"},
        )
    )
    embedding_service.retrieval_index = index
    worker = MemoryEmbeddingWorker(repository=repo, embedding_service=embedding_service)
    worker.process_payload(
        memory_id=first.memory_id,
        namespace=project_memory_namespace("project-1"),
    )
    assert repo.deleted_embedding_ids == [first.memory_id, first.memory_id]
    assert index.search(collection="focus_memory", query="stale", limit=5, filters={}) == []

    # Clean replacement drops redacted tag and resets embedding_status to pending
    cleaned = merge_duplicate_records(
        repo.records[first.memory_id],
        MemoryWriteRequest(
            kind=MemoryKind.PROJECT_FACT,
            scope=MemoryScope.PROJECT,
            visibility=MemoryVisibility.SHARED,
            namespace=project_memory_namespace("project-1"),
            content="Project deploys via OIDC without static keys.",
            summary="Deploys via OIDC",
            importance=0.95,
            semantic_key="deploy-rule",
        ),
    )
    assert "redacted" not in cleaned.tags
    assert cleaned.embedding_status == "pending"
    assert cleaned.updated_at > repo.records[first.memory_id].updated_at


@pytest.mark.parametrize(
    ("reason", "expected_status"),
    [
        ("inactive_memory", "pending"),
        ("empty_text", "pending"),
        ("embedding_repository_unavailable", "pending"),
        ("content_hash_match", "ready"),
    ],
)
def test_memory_embedding_worker_does_not_mark_ready_on_non_hash_match_skips(
    reason: str, expected_status: str
) -> None:
    repo = _FakeMemoryRepository()
    record = _memory_record(f"memory-skip-{reason}")
    repo.upsert_record(record)
    service = _RecordingEmbeddingService(result={"status": "skipped", "reason": reason})
    worker = MemoryEmbeddingWorker(repository=repo, embedding_service=service)

    worker.process_payload(memory_id=record.memory_id, namespace=record.namespace)

    assert repo.records[record.memory_id].embedding_status == expected_status


class _FakeMemoryRepository:
    def __init__(self) -> None:
        self.records: dict[str, MemoryRecord] = {}
        self.audit_events: list[MemoryAuditEvent] = []
        self.deleted_embedding_ids: list[str] = []

    def upsert_record(self, record: MemoryRecord) -> str:
        self.records[record.memory_id] = record
        return record.memory_id

    def get_record(self, memory_id: str) -> MemoryRecord | None:
        return self.records.get(memory_id)

    def delete_embedding(self, memory_id: str) -> bool:
        self.deleted_embedding_ids.append(memory_id)
        return True

    def update_record_embedding_status(
        self,
        *,
        memory_id: str,
        status: str,
        model_id: str | None,
        updated_at: datetime,
        expected_fingerprint: str | None = None,
    ) -> bool:
        record = self.records.get(memory_id)
        if record is None or record.status == MemoryStatus.FORGOTTEN or record.deleted_at:
            return False
        if (
            expected_fingerprint
            and record.fingerprint
            and record.fingerprint != expected_fingerprint
        ):
            return False
        self.records[memory_id] = record.model_copy(
            update={
                "embedding_status": status,
                "embedding_model_id": model_id,
                "embedding_updated_at": updated_at,
                "updated_at": updated_at,
            }
        )
        return True

    def find_existing(
        self,
        *,
        namespace: tuple[str, ...],
        fingerprint: str,
        semantic_key: str,
        kind: str | None = None,
        scope: str | None = None,
    ) -> MemoryRecord | None:
        for record in self.records.values():
            if record.namespace != namespace:
                continue
            if record.status == MemoryStatus.FORGOTTEN or record.deleted_at is not None:
                continue
            if kind and record.kind.value != kind:
                continue
            if scope and record.scope.value != scope:
                continue
            if record.fingerprint == fingerprint or record.semantic_key == semantic_key:
                return record
        return None

    def append_audit_event(self, event: MemoryAuditEvent) -> str:
        self.audit_events.append(event)
        return event.event_id


class _RecordingEmbeddingService:
    def __init__(self, *, result: dict[str, object] | None = None) -> None:
        self.calls: list[str] = []
        self.result = result or {"status": "written"}
        self.provider = None

    def ensure_embedding(self, record: MemoryRecord) -> dict[str, object]:
        self.calls.append(record.memory_id)
        return dict(self.result)


class _FailingEmbeddingService(_RecordingEmbeddingService):
    def ensure_embedding(self, record: MemoryRecord) -> dict[str, object]:
        self.calls.append(record.memory_id)
        raise RuntimeError("embedding backend unavailable")


def _memory_record(memory_id: str) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id,
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        status=MemoryStatus.ACTIVE,
        namespace=project_memory_namespace("project-1"),
        content="Project deploys from the release branch.",
        summary="Deploys from release branch",
        semantic_key=f"{memory_id}-semantic",
    )

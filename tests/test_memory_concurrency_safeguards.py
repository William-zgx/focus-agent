from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest
from psycopg.errors import UniqueViolation

from focus_agent.core.request_context import RequestContext
from focus_agent.core.types import PromptMode
from focus_agent.memory.dedupe import merge_duplicate_records
from focus_agent.memory.embedding import MemoryEmbeddingService
from focus_agent.memory.embedding_cleanup import (
    MemoryEmbeddingCleanupError,
    delete_embedding_artifacts,
)
from focus_agent.memory.embedding_providers import DeterministicTestEmbeddingProvider
from focus_agent.memory.embedding_worker import MemoryEmbeddingWorker
from focus_agent.memory.models import (
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemoryStatus,
    MemoryVisibility,
    MemoryWriteDecisionStatus,
    MemoryWriteRequest,
)
from focus_agent.memory.retriever import MemoryRetriever
from focus_agent.memory.service import MemoryService
from focus_agent.repositories.memory_repository import (
    MemoryMutationResult,
    MemoryRecordProtectedError,
    MemoryRecordStaleError,
)
from focus_agent.repositories.postgres_memory_repository import PostgresMemoryRepository
from focus_agent.retrieval import InMemoryRetrievalIndex
from focus_agent.storage.namespaces import project_memory_namespace

from .test_memory_service import _FakeMemoryRepository


def _request(content: str, *, importance: float = 0.5) -> MemoryWriteRequest:
    return MemoryWriteRequest(
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content=content,
        summary=content,
        user_id="user-1",
        root_thread_id="root-1",
        semantic_key="release-decision",
        importance=importance,
    )


def test_stale_merge_returns_conflict_after_bounded_retries():
    class StaleRepository(_FakeMemoryRepository):
        def update_record_if_current(self, _record, *, expected_updated_at):
            assert expected_updated_at is not None
            return MemoryMutationResult.STALE

    repository = StaleRepository()
    service = MemoryService(repository=repository)
    service.upsert_request(_request("release decision OLD"))

    result = service.upsert_request(_request("release decision NEW", importance=0.9))

    assert result.status == MemoryWriteDecisionStatus.CONFLICT
    assert result.action == "stale_revision"
    assert next(iter(repository.records.values())).content == "release decision OLD"


def test_stale_merge_retries_with_fresh_revision():
    class RetryOnceRepository(_FakeMemoryRepository):
        def __init__(self) -> None:
            super().__init__()
            self.mutation_calls = 0

        def update_record_if_current(self, record, *, expected_updated_at):
            self.mutation_calls += 1
            if self.mutation_calls == 1:
                return MemoryMutationResult.STALE
            return super().update_record_if_current(
                record,
                expected_updated_at=expected_updated_at,
            )

    repository = RetryOnceRepository()
    service = MemoryService(repository=repository)
    first = service.upsert_request(_request("release decision OLD"))

    result = service.upsert_request(_request("release decision NEW", importance=0.9))

    assert result.status == MemoryWriteDecisionStatus.MERGED
    assert result.memory_id == first.memory_id
    assert repository.mutation_calls == 2
    assert repository.records[first.memory_id].content == "release decision NEW"


def test_legacy_repository_merge_remains_compatible_but_postgres_requires_revision_checks():
    class WithoutRevisionRepository(_FakeMemoryRepository):
        update_record_if_current = None

    repository = WithoutRevisionRepository()
    service = MemoryService(repository=repository)
    service.upsert_request(_request("release decision OLD"))

    result = service.upsert_request(_request("release decision NEW", importance=0.9))

    assert result.status == MemoryWriteDecisionStatus.MERGED
    assert next(iter(repository.records.values())).content == "release decision NEW"
    assert callable(PostgresMemoryRepository.update_record_if_current)


class _EmbeddingStatusRepository(_FakeMemoryRepository):
    def __init__(self, *, accept_update: bool = True) -> None:
        super().__init__()
        self.accept_update = accept_update
        self.deleted_embedding_ids: list[str] = []

    def update_record_embedding_status(
        self,
        *,
        memory_id: str,
        status: str,
        model_id: str | None,
        updated_at: datetime,
        expected_fingerprint: str | None = None,
    ) -> bool:
        if not self.accept_update:
            return False
        return super().update_record_embedding_status(
            memory_id=memory_id,
            status=status,
            model_id=model_id,
            updated_at=updated_at,
            expected_fingerprint=expected_fingerprint,
        )

    def delete_embedding(self, memory_id: str) -> bool:
        self.deleted_embedding_ids.append(memory_id)
        return True


class _BlockingEmbedding:
    def __init__(self) -> None:
        self.provider = type("Provider", (), {"model_id": "test-embedding"})()
        self.read = threading.Event()
        self.release = threading.Event()

    def ensure_embedding(self, _record):
        self.read.set()
        if not self.release.wait(timeout=5):
            raise TimeoutError("test did not release embedding")
        return {"status": "written"}


def test_stale_embedding_completion_does_not_overwrite_newer_merge(monkeypatch):
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")
    repository = _EmbeddingStatusRepository()
    embedding = _BlockingEmbedding()
    service = MemoryService(repository=repository, embedding_service=embedding)
    worker_errors: list[BaseException] = []

    def write() -> None:
        try:
            service.upsert_request(_request("release decision OLD"))
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)

    thread = threading.Thread(target=write)
    thread.start()
    assert embedding.read.wait(timeout=5)
    memory_id = next(iter(repository.records))
    repository.records[memory_id] = merge_duplicate_records(
        repository.records[memory_id],
        _request("release decision NEWER", importance=0.9),
    )
    embedding.release.set()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert worker_errors == []
    assert repository.records[memory_id].content == "release decision NEWER"
    assert repository.records[memory_id].embedding_status == "pending"
    assert repository.deleted_embedding_ids == []


class _SuccessfulEmbedding:
    provider = type("Provider", (), {"model_id": "test-embedding"})()

    def __init__(self, result=None) -> None:
        self.result = result or {"status": "written"}

    def ensure_embedding(self, _record):
        return dict(self.result)


def test_rejected_embedding_status_deletes_late_embedding(monkeypatch):
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")
    repository = _EmbeddingStatusRepository(accept_update=False)
    record = MemoryRecord(
        memory_id="memory-late-embedding",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision OLD",
        summary="release decision OLD",
        semantic_key="release-decision",
    )
    repository.upsert_record(
        record.model_copy(
            update={
                "status": MemoryStatus.FORGOTTEN,
                "deleted_at": datetime.now(UTC),
            }
        )
    )
    service = MemoryService(repository=repository, embedding_service=_SuccessfulEmbedding())

    service._write_embedding_best_effort(record)

    assert repository.deleted_embedding_ids == [record.memory_id]


def test_embedding_service_rejection_removes_index_and_embedding():
    class ProtectedRepository(_EmbeddingStatusRepository):
        def upsert_memory_embedding(self, *_args, **_kwargs):
            raise MemoryRecordProtectedError("memory-late-embedding")

    repository = ProtectedRepository()
    record = MemoryRecord(
        memory_id="memory-late-embedding",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision OLD",
        summary="release decision OLD",
        semantic_key="release-decision",
    )
    repository.upsert_record(record)
    index = InMemoryRetrievalIndex()
    service = MemoryEmbeddingService(
        repository=repository,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index,
    )

    result = service.ensure_embedding(record)

    assert result["status"] == "rejected"
    assert result["reason"] == "memory_protected"
    assert repository.deleted_embedding_ids == [record.memory_id]
    assert index.search(collection="focus_memory", query="release", limit=5, filters={}) == []


def test_unique_violation_during_first_write_retries_as_merge():
    class UniqueOnceRepository(_FakeMemoryRepository):
        def __init__(self) -> None:
            super().__init__()
            self.raise_once = True

        def upsert_record(self, record):
            result = super().upsert_record(record)
            if self.raise_once:
                self.raise_once = False
                raise UniqueViolation
            return result

    repository = UniqueOnceRepository()
    service = MemoryService(repository=repository)

    result = service.upsert_request(_request("release decision OLD"))

    assert result.status == MemoryWriteDecisionStatus.MERGED
    assert len(repository.records) == 1


def test_null_fingerprint_record_is_retrievable_after_embedding():
    class WritableEmbeddingRepository(_EmbeddingStatusRepository):
        def upsert_memory_embedding(self, memory_id, **_kwargs):
            return memory_id

    repository = WritableEmbeddingRepository()
    record = MemoryRecord(
        memory_id="memory-null-fingerprint-retrieval",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision OLD",
        summary="release decision OLD",
        semantic_key="release-decision",
        fingerprint=None,
    )
    repository.upsert_record(record)
    index = InMemoryRetrievalIndex()
    embedding = MemoryEmbeddingService(
        repository=repository,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index,
    )
    assert embedding.ensure_embedding(record)["status"] == "written"

    bundle = MemoryRetriever(repository=repository, retrieval_index=index).retrieve_for_turn(
        context=RequestContext(user_id="user-1", root_thread_id="root-1", project_id="project-1"),
        state={},
        query="release decision",
        prompt_mode=PromptMode.EXPLORE,
    )

    assert [hit.record.memory_id for hit in bundle.hits] == [record.memory_id]
    assert bundle.retrieval_plan["source"] == "zvec"


def test_stale_merge_does_not_recreate_forgotten_memory_with_new_id():
    class StaleThenForgetRepository(_FakeMemoryRepository):
        def update_record_if_current(self, _record, *, expected_updated_at):
            for record in list(self.records.values()):
                self.forget_record(memory_id=record.memory_id)
            return MemoryMutationResult.STALE

    repository = StaleThenForgetRepository()
    service = MemoryService(repository=repository)
    first = service.upsert_request(_request("release decision OLD"))

    result = service.upsert_request(_request("release decision NEW", importance=0.9))

    assert result.status == MemoryWriteDecisionStatus.SKIPPED
    assert result.action == "protected"
    assert result.memory_id == first.memory_id
    assert list(repository.records) == [first.memory_id]
    assert repository.records[first.memory_id].status == MemoryStatus.FORGOTTEN


def test_worker_stale_result_raises_for_durable_retry():
    repository = _EmbeddingStatusRepository()
    record = MemoryRecord(
        memory_id="memory-stale-worker",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision OLD",
        summary="release decision OLD",
        semantic_key="release-decision",
    )
    repository.upsert_record(record)
    worker = MemoryEmbeddingWorker(
        repository=repository,
        embedding_service=_SuccessfulEmbedding(),
    )
    worker.embedding_service.result = {"status": "stale"}

    with pytest.raises(MemoryRecordStaleError):
        worker.process_payload(memory_id=record.memory_id, namespace=record.namespace)


def test_cleanup_attempts_both_backends_before_raising():
    repository = _EmbeddingStatusRepository()

    class FailingIndex:
        def delete(self, **_kwargs):
            raise RuntimeError("index unavailable")

    with pytest.raises(MemoryEmbeddingCleanupError):
        delete_embedding_artifacts(
            repository,
            "memory-late-embedding",
            retrieval_index=FailingIndex(),
        )

    assert repository.deleted_embedding_ids == ["memory-late-embedding"]


def test_worker_fingerprint_drift_raises_stale_error_instead_of_silent_success():
    repository = _EmbeddingStatusRepository()
    record = MemoryRecord(
        memory_id="memory-drift-worker",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision OLD",
        summary="release decision OLD",
        semantic_key="release-decision",
        fingerprint="fp-old",
    )
    repository.upsert_record(record)

    class DriftDuringEmbedding:
        provider = type("Provider", (), {"model_id": "test-embedding"})()

        def ensure_embedding(self, _record):
            repository.records[record.memory_id] = record.model_copy(
                update={
                    "content": "release decision NEW",
                    "summary": "release decision NEW",
                    "fingerprint": "fp-new",
                }
            )
            return {"status": "written"}

    worker = MemoryEmbeddingWorker(
        repository=repository,
        embedding_service=DriftDuringEmbedding(),
    )

    with pytest.raises(MemoryRecordStaleError):
        worker.process_payload(memory_id=record.memory_id, namespace=record.namespace)

    assert repository.records[record.memory_id].embedding_status == "pending"
    assert repository.deleted_embedding_ids == []


def test_worker_cleanup_error_does_not_mask_final_failure_audit_event():
    repository = _EmbeddingStatusRepository()
    record = MemoryRecord(
        memory_id="memory-cleanup-error-audit",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision OLD",
        summary="release decision OLD",
        semantic_key="release-decision",
    )
    repository.upsert_record(record)

    class CleanupFailingEmbedding:
        provider = type("Provider", (), {"model_id": "test-embedding"})()

        def ensure_embedding(self, _record):
            raise MemoryEmbeddingCleanupError("retrieval index down")

    worker = MemoryEmbeddingWorker(
        repository=repository,
        embedding_service=CleanupFailingEmbedding(),
    )

    with pytest.raises(MemoryEmbeddingCleanupError):
        worker.process_payload(
            memory_id=record.memory_id,
            namespace=record.namespace,
            attempt=3,
            max_attempts=3,
        )

    assert any(event.action == "embedding_failed" for event in repository.audit_events)


def test_unique_violation_exhaustion_on_insert_and_update_returns_conflict_decision():
    class AlwaysUniqueViolationInsert(_FakeMemoryRepository):
        def upsert_record(self, _record):
            raise UniqueViolation

    insert_repo = AlwaysUniqueViolationInsert()
    insert_service = MemoryService(repository=insert_repo)
    insert_result = insert_service.upsert_request(_request("release decision NEW"))
    assert insert_result.status == MemoryWriteDecisionStatus.CONFLICT
    assert insert_result.action == "unique_violation"
    assert insert_result.reason == "unique_violation"

    class AlwaysUniqueViolationUpdate(_FakeMemoryRepository):
        def update_record_if_current(self, _record, *, expected_updated_at):
            del expected_updated_at
            raise UniqueViolation

    update_repo = AlwaysUniqueViolationUpdate()
    update_service = MemoryService(repository=update_repo)
    first = update_service.upsert_request(_request("release decision OLD"))
    update_result = update_service.upsert_request(_request("release decision NEW", importance=0.9))
    assert update_result.status == MemoryWriteDecisionStatus.CONFLICT
    assert update_result.action == "unique_violation"
    assert update_result.reason == "unique_violation"
    assert update_result.memory_id == first.memory_id


def test_concurrent_derived_semantic_key_change_is_not_mistaken_for_protected():
    class SemanticKeyMutatingRepository(_FakeMemoryRepository):
        def __init__(self) -> None:
            super().__init__()
            self.mutated = False

        def update_record_if_current(self, record, *, expected_updated_at):
            if not self.mutated:
                self.mutated = True
                current = self.records[record.memory_id]
                self.records[record.memory_id] = current.model_copy(
                    update={
                        "semantic_key": "mutated-concurrently",
                        "fingerprint": "fp-mutated-concurrently",
                    }
                )
                return MemoryMutationResult.STALE
            return super().update_record_if_current(
                record,
                expected_updated_at=expected_updated_at,
            )

    repository = SemanticKeyMutatingRepository()
    service = MemoryService(repository=repository)
    initial = service.upsert_request(_request("release decision OLD"))

    result = service.upsert_request(_request("release decision NEW", importance=0.9))

    assert result.status == MemoryWriteDecisionStatus.ACCEPTED
    assert result.action == "written"
    assert result.memory_id != initial.memory_id
    assert len(repository.records) == 2


def test_ensure_embedding_deletes_retrieval_doc_when_record_forgotten_or_drifted_after_upsert():
    class MutatingOnUpsertIndex(InMemoryRetrievalIndex):
        def __init__(self, on_upsert) -> None:
            super().__init__()
            self._on_upsert = on_upsert

        def upsert(self, document):
            super().upsert(document)
            self._on_upsert()

    class WritableRepo(_EmbeddingStatusRepository):
        def upsert_memory_embedding(self, memory_id, **_kwargs):
            return memory_id

    # Case 1: forgotten between embedding upsert and retrieval index verification
    repo_forgotten = WritableRepo()
    rec_forgotten = MemoryRecord(
        memory_id="mem-post-upsert-forgotten",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision SECRET",
        summary="release decision SECRET",
        semantic_key="release-decision",
    )
    repo_forgotten.upsert_record(rec_forgotten)
    index_forgotten = MutatingOnUpsertIndex(
        lambda: repo_forgotten.forget_record(memory_id=rec_forgotten.memory_id)
    )
    svc_forgotten = MemoryEmbeddingService(
        repository=repo_forgotten,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index_forgotten,
    )
    res_forgotten = svc_forgotten.ensure_embedding(rec_forgotten)
    assert res_forgotten["status"] == "rejected"
    assert repo_forgotten.deleted_embedding_ids == [rec_forgotten.memory_id]
    assert (
        index_forgotten.search(collection="focus_memory", query="SECRET", limit=5, filters={}) == []
    )

    # Case 2: drifted fingerprint between embedding upsert and retrieval index verification
    repo_drifted = WritableRepo()
    rec_drifted = MemoryRecord(
        memory_id="mem-post-upsert-drifted",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision V1",
        summary="release decision V1",
        semantic_key="release-decision",
        fingerprint="fp-v1",
    )
    repo_drifted.upsert_record(rec_drifted)
    index_drifted = MutatingOnUpsertIndex(
        lambda: repo_drifted.upsert_record(
            rec_drifted.model_copy(
                update={
                    "content": "release decision V2",
                    "summary": "release decision V2",
                    "fingerprint": "fp-v2",
                }
            )
        )
    )
    svc_drifted = MemoryEmbeddingService(
        repository=repo_drifted,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index_drifted,
    )
    res_drifted = svc_drifted.ensure_embedding(rec_drifted)
    assert res_drifted["status"] == "stale"
    assert index_drifted.search(collection="focus_memory", query="V1", limit=5, filters={}) == []


def test_stale_retrieval_cleanup_preserves_newer_revision_completed_during_cleanup():
    class WritableRepo(_EmbeddingStatusRepository):
        def upsert_memory_embedding(self, memory_id, **_kwargs):
            return memory_id

    class RacingIndex(InMemoryRetrievalIndex):
        def __init__(self) -> None:
            super().__init__()
            self.on_upsert = None
            self.on_delete = None

        def upsert(self, document):
            super().upsert(document)
            if self.on_upsert is not None:
                callback = self.on_upsert
                self.on_upsert = None
                callback()

        def delete(self, *, collection, doc_id, expected_fingerprint=None):
            if self.on_delete is not None:
                callback = self.on_delete
                self.on_delete = None
                callback()
            kwargs = (
                {"expected_fingerprint": expected_fingerprint}
                if expected_fingerprint is not None
                else {}
            )
            super().delete(collection=collection, doc_id=doc_id, **kwargs)

    repository = WritableRepo()
    record_v1 = MemoryRecord(
        memory_id="memory-stale-retrieval-race",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision V1",
        summary="release decision V1",
        semantic_key="release-decision",
        fingerprint="fp-v1",
    )
    record_v2 = record_v1.model_copy(
        update={
            "content": "release decision V2",
            "summary": "release decision V2",
            "fingerprint": "fp-v2",
        }
    )
    repository.upsert_record(record_v1)
    index = RacingIndex()
    service = MemoryEmbeddingService(
        repository=repository,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index,
    )
    index.on_upsert = lambda: repository.upsert_record(record_v2)
    newer_results = []
    index.on_delete = lambda: newer_results.append(service.ensure_embedding(record_v2))

    stale_result = service.ensure_embedding(record_v1)

    assert stale_result["status"] == "stale"
    assert [result["status"] for result in newer_results] == ["written"]
    hits = index.search(collection="focus_memory", query="V2", limit=5, filters={})
    assert [hit.fields["fingerprint"] for hit in hits] == ["fp-v2"]


def test_redacted_cleanup_preserves_clean_replacement_completed_during_cleanup(monkeypatch):
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "false")

    class RacingRedactionRepository(_EmbeddingStatusRepository):
        def __init__(self) -> None:
            super().__init__()
            self.embeddings = {}
            self.on_delete = None

        def upsert_memory_embedding(self, memory_id, **kwargs):
            self.embeddings[memory_id] = kwargs["content_hash"]
            return memory_id

        def delete_embedding(self, memory_id, expected_fingerprint=None):
            if self.on_delete is not None:
                callback = self.on_delete
                self.on_delete = None
                callback()
            current = self.get_record(memory_id)
            if (
                expected_fingerprint is not None
                and current is not None
                and current.fingerprint != expected_fingerprint
            ):
                return False
            self.embeddings.pop(memory_id, None)
            self.deleted_embedding_ids.append(memory_id)
            return True

    repository = RacingRedactionRepository()
    redacted = MemoryRecord(
        memory_id="memory-redacted-cleanup-race",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision [redacted]",
        summary="release decision [redacted]",
        semantic_key="release-decision",
        fingerprint="fp-redacted",
        tags=["redacted"],
    )
    clean = redacted.model_copy(
        update={
            "content": "release decision clean replacement",
            "summary": "release decision clean replacement",
            "fingerprint": "fp-clean",
            "tags": [],
            "embedding_status": "pending",
        }
    )
    repository.upsert_record(redacted)
    index = InMemoryRetrievalIndex()
    embedding = MemoryEmbeddingService(
        repository=repository,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index,
    )
    service = MemoryService(
        repository=repository,
        embedding_service=embedding,
        retrieval_index=index,
    )

    def complete_clean_replacement() -> None:
        repository.upsert_record(clean)
        service._write_embedding_best_effort(clean)

    repository.on_delete = complete_clean_replacement
    service._write_embedding_best_effort(redacted)

    assert repository.records[redacted.memory_id].embedding_status == "ready"
    assert redacted.memory_id in repository.embeddings
    assert repository.deleted_embedding_ids == []
    hits = index.search(collection="focus_memory", query="clean replacement", limit=5, filters={})
    assert [hit.fields["fingerprint"] for hit in hits] == ["fp-clean"]


def test_redacted_cleanup_purges_pre_redaction_fingerprint():
    class WritableRepo(_EmbeddingStatusRepository):
        def upsert_memory_embedding(self, memory_id, **_kwargs):
            return memory_id

    repository = WritableRepo()
    original = MemoryRecord(
        memory_id="memory-redaction-fingerprint-change",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="api key SECRET123",
        summary="api key SECRET123",
        semantic_key="api-key",
        fingerprint="fp-before-redaction",
    )
    redacted = original.model_copy(
        update={
            "content": "api key [redacted]",
            "summary": "api key [redacted]",
            "fingerprint": "fp-redacted",
            "tags": ["redacted"],
        }
    )
    repository.upsert_record(original)
    index = InMemoryRetrievalIndex()
    embedding = MemoryEmbeddingService(
        repository=repository,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index,
    )
    assert embedding.ensure_embedding(original)["status"] == "written"
    assert index.search(collection="focus_memory", query="SECRET123", limit=5, filters={})
    repository.upsert_record(redacted)
    service = MemoryService(
        repository=repository,
        embedding_service=embedding,
        retrieval_index=index,
    )

    service._write_embedding_best_effort(redacted)

    assert index.search(collection="focus_memory", query="SECRET123", limit=5, filters={}) == []


def test_stale_write_restores_existing_newer_index_revision_before_cleanup():
    class WritableRepo(_EmbeddingStatusRepository):
        def upsert_memory_embedding(self, memory_id, **_kwargs):
            return memory_id

    class MutatingIndex(InMemoryRetrievalIndex):
        def __init__(self):
            super().__init__()
            self.on_upsert = None

        def upsert(self, document):
            super().upsert(document)
            if self.on_upsert is not None:
                callback = self.on_upsert
                self.on_upsert = None
                callback()

    repository = WritableRepo()
    record_v1 = MemoryRecord(
        memory_id="memory-stale-overwrite-ordering",
        kind=MemoryKind.PROJECT_FACT,
        scope=MemoryScope.PROJECT,
        visibility=MemoryVisibility.SHARED,
        namespace=project_memory_namespace("project-1"),
        content="release decision V1",
        summary="release decision V1",
        semantic_key="release-decision",
        fingerprint="fp-v1",
    )
    record_v2 = record_v1.model_copy(
        update={
            "content": "release decision V2",
            "summary": "release decision V2",
            "fingerprint": "fp-v2",
        }
    )
    index = MutatingIndex()
    service = MemoryEmbeddingService(
        repository=repository,
        provider=DeterministicTestEmbeddingProvider(dimensions=3),
        retrieval_index=index,
    )
    repository.upsert_record(record_v2)
    assert service.ensure_embedding(record_v2)["status"] == "written"
    repository.upsert_record(record_v1)
    index.on_upsert = lambda: repository.upsert_record(record_v2)

    assert service.ensure_embedding(record_v1)["status"] == "stale"

    hits = index.search(collection="focus_memory", query="V2", limit=5, filters={})
    assert [hit.fields["fingerprint"] for hit in hits] == ["fp-v2"]


def test_protected_cleanup_fails_closed_for_unguarded_third_party_index():
    class LegacyIndex:
        def __init__(self):
            self.deleted = False

        def delete(self, *, collection, doc_id):
            self.deleted = True

    repository = _EmbeddingStatusRepository()
    index = LegacyIndex()

    with pytest.raises(MemoryEmbeddingCleanupError):
        delete_embedding_artifacts(
            repository,
            "memory-legacy-index",
            retrieval_index=index,
            expected_fingerprint="fp-redacted",
            purge_stale=True,
        )

    assert not index.deleted

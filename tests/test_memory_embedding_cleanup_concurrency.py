from __future__ import annotations

import pytest

from focus_agent.memory.embedding import MemoryEmbeddingService
from focus_agent.memory.embedding_cleanup import (
    MemoryEmbeddingCleanupError,
    delete_embedding_artifacts,
)
from focus_agent.memory.embedding_providers import DeterministicTestEmbeddingProvider
from focus_agent.memory.models import (
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemoryVisibility,
)
from focus_agent.memory.service import MemoryService
from focus_agent.retrieval import InMemoryRetrievalIndex
from focus_agent.storage.namespaces import project_memory_namespace
from tests.test_memory_concurrency_safeguards import _EmbeddingStatusRepository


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

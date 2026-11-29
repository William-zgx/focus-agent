import json
from threading import RLock
from types import SimpleNamespace

import pytest

from focus_agent.retrieval import InMemoryRetrievalIndex, RetrievalDocument
from focus_agent.retrieval.artifacts import index_artifact_content
from focus_agent.retrieval.trajectory import index_trajectory_record, search_trajectory
from focus_agent.retrieval.zvec_index import (
    ZvecRetrievalIndex,
    _document_delete_filter,
    _raise_if_bad_status,
)


class _FakeEmbeddingProvider:
    def embed(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]


def test_in_memory_retrieval_index_filters_and_scores_documents():
    index = InMemoryRetrievalIndex()
    index.upsert(
        RetrievalDocument(
            collection="focus_memory",
            doc_id="memory:1",
            source_id="1",
            text="zvec semantic memory",
            fields={"namespace": ("conversation", "root-1", "main"), "status": "active"},
        )
    )

    hits = index.search(
        collection="focus_memory",
        query="semantic",
        limit=5,
        filters={"namespace": ("conversation", "root-1", "main"), "status": "active"},
    )

    assert [hit.source_id for hit in hits] == ["1"]


def test_trajectory_record_indexes_turn_and_steps():
    index = InMemoryRetrievalIndex()
    record = SimpleNamespace(
        id="turn-1",
        thread_id="thread-1",
        root_thread_id="root-1",
        status="success",
        kind="chat.turn",
        scene="technical_deep_dive",
        task_brief="Migrate retrieval to Zvec",
        user_message="How should we migrate RAG?",
        answer="Use Zvec with fallback.",
        error=None,
        plan_meta={},
        trajectory=[
            SimpleNamespace(
                tool="search_code",
                args={"query": "retrieval"},
                observation="found retrieval code",
                error=None,
            )
        ],
    )

    index_trajectory_record(
        retrieval_index=index,
        embedding_provider=_FakeEmbeddingProvider(),
        record=record,
    )
    hits = search_trajectory(
        retrieval_index=index,
        embedding_provider=_FakeEmbeddingProvider(),
        query="retrieval Zvec",
    )

    assert {hit.doc_id for hit in hits} == {
        "trajectory:turn-1:turn",
        "trajectory:turn-1:step:0",
    }


def test_artifact_content_indexes_chunks_with_hash_metadata():
    index = InMemoryRetrievalIndex()

    chunk_count = index_artifact_content(
        retrieval_index=index,
        embedding_provider=_FakeEmbeddingProvider(),
        artifact_id="notes.md",
        title="Notes",
        content=f"{'alpha ' * 240}beta marker",
        thread_id="thread-1",
    )

    hits = index.search(
        collection="focus_artifact_chunks",
        query="beta marker",
        vector=[1.0, 0.0, 0.0],
        limit=5,
    )

    assert chunk_count == 2
    assert hits[0].fields["artifact_id"] == "notes.md"
    assert hits[0].fields["thread_id"] == "thread-1"
    assert hits[0].fields["artifact_hash"]


def test_artifact_indexing_embeds_chunks_in_batches():
    class _RecordingEmbeddingProvider:
        def __init__(self):
            self.calls = []

        def embed(self, texts):
            self.calls.append(len(texts))
            return [[1.0, 0.0, 0.0] for _ in texts]

    provider = _RecordingEmbeddingProvider()
    index = InMemoryRetrievalIndex()

    chunk_count = index_artifact_content(
        retrieval_index=index,
        embedding_provider=provider,
        artifact_id="big.md",
        title="Big",
        content="x" * (1200 * 70),
    )

    assert chunk_count == 70
    assert provider.calls == [64, 6]
    assert index.stats()["collections"] == {"focus_artifact_chunks": 70}


def test_in_memory_retrieval_index_matches_chinese_queries_by_bigram():
    index = InMemoryRetrievalIndex()
    index.upsert(
        RetrievalDocument(
            collection="focus_memory",
            doc_id="memory:cjk",
            source_id="cjk",
            text="检索服务超时需要重试",
            fields={},
        )
    )
    index.upsert(
        RetrievalDocument(
            collection="focus_memory",
            doc_id="memory:other",
            source_id="other",
            text="前端样式调整",
            fields={},
        )
    )

    hits = index.search(collection="focus_memory", query="检索服务的超时", limit=5)

    assert [hit.source_id for hit in hits] == ["cjk"]
    assert hits[0].score >= 0.5


class _FakeZvecCollection:
    def __init__(self, fields):
        self.document = SimpleNamespace(id="memory:1", fields=fields)
        self.delete_calls = []
        self.delete_filters = []

    def fetch(self, ids):
        if self.document is None:
            return {}
        return {
            ids: SimpleNamespace(
                id=self.document.id,
                fields=dict(self.document.fields),
            )
        }

    def delete(self, ids):
        self.delete_calls.append(ids)
        self.document = None

    def delete_by_filter(self, filter):
        self.delete_filters.append(filter)
        if self.document is not None and filter == _document_delete_filter(self.document.fields):
            self.document = None


def _zvec_index(collection):
    index = ZvecRetrievalIndex.__new__(ZvecRetrievalIndex)
    index._collections = {"focus_memory": collection}
    index._lock = RLock()
    return index


def _zvec_memory_fields(fingerprint, text="release decision V1"):
    metadata = {} if fingerprint is None else {"fingerprint": fingerprint}
    return {
        "source_id": "1",
        "text": text,
        "metadata_json": json.dumps(metadata),
    }


def test_zvec_guarded_delete_preserves_newer_live_revision():
    collection = _FakeZvecCollection(_zvec_memory_fields("fp-v2", "release decision V2"))

    _zvec_index(collection).delete(
        collection="focus_memory",
        doc_id="memory:1",
        expected_fingerprint="fp-v1",
        live_fingerprint=lambda: "fp-v2",
    )

    assert collection.document is not None
    assert collection.delete_calls == []
    assert collection.delete_filters == []


def test_zvec_protected_delete_purges_old_and_legacy_documents():
    for fingerprint in ("fp-old", None):
        collection = _FakeZvecCollection(_zvec_memory_fields(fingerprint))

        _zvec_index(collection).delete(
            collection="focus_memory",
            doc_id="memory:1",
            expected_fingerprint="fp-redacted",
            purge_stale=True,
            live_fingerprint=lambda: None,
        )

        assert collection.document is None
        assert collection.delete_calls == []
        assert len(collection.delete_filters) == 1

    live_legacy = _FakeZvecCollection(_zvec_memory_fields(None, "legacy clean replacement"))
    _zvec_index(live_legacy).delete(
        collection="focus_memory",
        doc_id="memory:1",
        expected_fingerprint="fp-redacted",
        purge_stale=True,
        live_fingerprint=lambda: "fp-clean",
    )
    assert live_legacy.document is not None
    assert live_legacy.delete_filters == []


def test_zvec_compare_delete_does_not_remove_replacement_after_fetch():
    collection = _FakeZvecCollection(_zvec_memory_fields("fp-old", "old secret"))

    def complete_clean_replacement():
        collection.document = SimpleNamespace(
            id="memory:1",
            fields=_zvec_memory_fields("fp-clean", "clean replacement"),
        )
        return "fp-clean"

    _zvec_index(collection).delete(
        collection="focus_memory",
        doc_id="memory:1",
        expected_fingerprint="fp-redacted",
        purge_stale=True,
        live_fingerprint=complete_clean_replacement,
    )

    assert collection.document is not None
    assert json.loads(collection.document.fields["metadata_json"]) == {"fingerprint": "fp-clean"}
    assert len(collection.delete_filters) == 1


def test_real_zvec_guarded_delete_uses_non_fts_filter(tmp_path):
    zvec = pytest.importorskip("zvec")
    index = ZvecRetrievalIndex(data_dir=tmp_path / "zvec", dimensions=3)
    collection = index._collection("focus_memory")
    doc_id = "memory-m1"
    metadata = json.dumps(
        {
            "fingerprint": "fp-old",
            "content_hash": "hash-old",
        },
        ensure_ascii=False,
    )
    _raise_if_bad_status(
        collection.upsert(
            zvec.Doc(
                id=doc_id,
                fields={
                    "source_id": "m1",
                    "source_type": "memory",
                    "text": 'secret "x" \\ 发布',
                    "metadata_json": metadata,
                },
                vectors={"dense_embedding": [0.1, 0.2, 0.3]},
            )
        )
    )

    index.delete(
        collection="focus_memory",
        doc_id=doc_id,
        expected_fingerprint="fp-redacted",
        purge_stale=True,
        live_fingerprint=lambda: None,
    )

    assert not collection.fetch(ids=doc_id)

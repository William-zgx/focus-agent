from __future__ import annotations

import pytest

from focus_agent.memory.embedding_repository_adapter import (
    _existing_memory_embedding_content_hash,
)
from focus_agent.repositories.postgres_memory_embeddings import PostgresMemoryEmbeddingMixin
from focus_agent.repositories.postgres_memory_repository import PostgresMemoryRepository
from tests.test_postgres_memory_repository import (
    _FakeConnection,
    _FakeCursor,
    _FakePostgresMemoryDB,
    _memory_record,
)


def test_postgres_memory_repository_embedding_payload_aliases(monkeypatch):
    db = _FakePostgresMemoryDB()
    monkeypatch.setattr(
        "focus_agent.repositories.postgres_memory_repository.psycopg.connect",
        lambda uri, row_factory=None: _FakeConnection(db),
    )
    repo = PostgresMemoryRepository("postgresql://example")
    repo.upsert_record(
        _memory_record(
            memory_id="mem-1",
            namespace=("conversation", "root-1", "main"),
            summary="parent memory",
            content="parent memory",
            fingerprint="fp-parent",
            semantic_key="sk-parent",
        )
    )

    assert (
        repo.upsert_memory_embedding(
            {
                "memory_id": "mem-1",
                "namespace": ("conversation", "root-1", "main"),
                "embedding": [0.4, 0.5],
                "provider_id": "deterministic_test",
                "model_id": "deterministic-test",
                "dimensions": 2,
                "content_hash": "hash-1",
                "metadata": {"source": "payload"},
            }
        )
        == "mem-1"
    )

    metadata = repo.get_memory_embedding("mem-1")
    assert metadata is not None
    assert metadata.model_id == "deterministic-test"
    assert metadata.dimensions == 2
    assert metadata.status == "active"
    assert metadata.metadata == {"source": "payload"}
    assert repo.delete_memory_embedding("mem-1")
    assert repo.get_memory_embedding("mem-1") is None


def test_postgres_get_embedding_metadata_selects_latest_live_row(monkeypatch):
    executed: list[str] = []

    class _RecordingCursor(_FakeCursor):
        def execute(self, sql: str, params=None) -> None:
            executed.append(" ".join(sql.split()))
            super().execute(sql, params)

    class _RecordingConnection(_FakeConnection):
        def cursor(self) -> _FakeCursor:
            return _RecordingCursor(self.db)

    db = _FakePostgresMemoryDB()
    monkeypatch.setattr(
        "focus_agent.repositories.postgres_memory_repository.psycopg.connect",
        lambda uri, row_factory=None: _RecordingConnection(db),
    )
    PostgresMemoryRepository("postgresql://example").get_embedding_metadata("mem-1")

    assert executed[-1].endswith(
        "WHERE memory_id = %s AND deleted_at IS NULL "
        "ORDER BY updated_at DESC, embedding_id DESC LIMIT 1"
    )


def test_postgres_forget_record_runs_atomically_in_single_transaction(monkeypatch):
    db = _FakePostgresMemoryDB()
    executed_per_conn: list[list[str]] = []

    class _TrackingCursor(_FakeCursor):
        def __init__(self, db_ref: _FakePostgresMemoryDB, log: list[str]) -> None:
            super().__init__(db_ref)
            self._log = log

        def execute(self, sql: str, params=None) -> None:
            self._log.append(" ".join(sql.split()))
            super().execute(sql, params)

    class _TrackingConnection(_FakeConnection):
        def __init__(self, db_ref: _FakePostgresMemoryDB) -> None:
            super().__init__(db_ref)
            self.log: list[str] = []
            executed_per_conn.append(self.log)

        def cursor(self) -> _FakeCursor:
            return _TrackingCursor(self.db, self.log)

    monkeypatch.setattr(
        "focus_agent.repositories.postgres_memory_repository.psycopg.connect",
        lambda uri, row_factory=None: _TrackingConnection(db),
    )
    repo = PostgresMemoryRepository("postgresql://example")
    record = _memory_record(
        memory_id="mem-atomic-forget",
        namespace=("conversation", "root-1", "main"),
        summary="atomic forget",
        content="atomic forget content",
        fingerprint="fp-atomic",
        semantic_key="sk-atomic",
    )
    repo.upsert_record(record)
    repo.upsert_embedding(
        memory_id=record.memory_id,
        namespace=record.namespace,
        embedding=[0.2, 0.3, 0.4],
        provider_id="p1",
        model_id="m1",
        content_hash="h1",
    )
    before_conns = len(executed_per_conn)

    tombstone_id = repo.forget_record(
        memory_id=record.memory_id,
        namespace=record.namespace,
        actor="tester",
        reason="atomic_test",
    )

    assert tombstone_id
    forget_conns = executed_per_conn[before_conns:]
    assert len(forget_conns) == 1
    statements = forget_conns[0]
    assert len(statements) == 4
    assert "FROM focus_memories WHERE memory_id = %s FOR UPDATE" in statements[0]
    assert statements[1].startswith("UPDATE focus_memories SET")
    assert statements[2].startswith("INSERT INTO focus_memory_tombstones")
    assert statements[3].startswith("DELETE FROM focus_memory_embeddings WHERE memory_id = %s")


def test_postgres_get_embedding_metadata_filters_by_provider_and_model(monkeypatch):
    db = _FakePostgresMemoryDB()
    list_calls = 0

    class _RecordingCursor(_FakeCursor):
        def execute(self, sql: str, params=None) -> None:
            nonlocal list_calls
            normalized = " ".join(sql.split())
            if (
                normalized.startswith("SELECT embedding_id")
                and "LIMIT %(limit)s OFFSET %(offset)s" in normalized
            ):
                list_calls += 1
            super().execute(sql, params)

    class _RecordingConnection(_FakeConnection):
        def cursor(self) -> _FakeCursor:
            return _RecordingCursor(self.db)

    monkeypatch.setattr(
        "focus_agent.repositories.postgres_memory_repository.psycopg.connect",
        lambda uri, row_factory=None: _RecordingConnection(db),
    )

    repo = PostgresMemoryRepository("postgresql://example")
    record = _memory_record(
        memory_id="mem-multi-provider",
        namespace=("conversation", "root-1", "main"),
        summary="multi",
        content="multi provider",
        fingerprint="fp-multi",
        semantic_key="sk-multi",
    )
    repo.upsert_record(record)
    repo.upsert_embedding(
        memory_id=record.memory_id,
        namespace=record.namespace,
        embedding=[0.1, 0.2],
        provider_id="prov-a",
        model_id="mod-a",
        content_hash="hash-a",
    )
    repo.upsert_embedding(
        memory_id=record.memory_id,
        namespace=record.namespace,
        embedding=[0.3, 0.4],
        provider_id="prov-b",
        model_id="mod-b",
        content_hash="hash-b",
    )

    found_hash = _existing_memory_embedding_content_hash(
        repo,
        memory_id=record.memory_id,
        namespace=record.namespace,
        provider_id="prov-a",
        model_id="mod-a",
    )

    assert found_hash == "hash-a"
    assert list_calls == 0


class _GuardedDeleteCursor:
    def __init__(self, parent):
        self.parent = parent
        self.calls = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))
        if "DELETE FROM focus_memory_embeddings" in sql:
            self.rowcount = 1

    def fetchone(self):
        return self.parent


class _GuardedDeleteRepository(PostgresMemoryEmbeddingMixin):
    def __init__(self, parent):
        self.cursor = _GuardedDeleteCursor(parent)

    def _cursor(self, dict_row=False):
        return self.cursor


@pytest.mark.parametrize(
    ("parent", "expected_deleted"),
    [
        (
            {
                "fingerprint": "fp-v2",
                "status": "active",
                "deleted_at": None,
                "tombstoned": False,
            },
            False,
        ),
        (
            {
                "fingerprint": "fp-newer",
                "status": "active",
                "deleted_at": None,
                "tombstoned": False,
                "data_json": {"tags": ["redacted"]},
            },
            True,
        ),
        (
            {
                "fingerprint": "fp-cleanup",
                "status": "active",
                "deleted_at": None,
                "tombstoned": False,
            },
            True,
        ),
        (
            {
                "fingerprint": None,
                "status": "active",
                "deleted_at": None,
                "tombstoned": False,
            },
            True,
        ),
        (
            {
                "fingerprint": "fp-newer",
                "status": "forgotten",
                "deleted_at": None,
                "tombstoned": False,
            },
            True,
        ),
        (
            {
                "fingerprint": "fp-newer",
                "status": "active",
                "deleted_at": None,
                "tombstoned": True,
            },
            True,
        ),
    ],
)
def test_postgres_guarded_delete_locks_parent_and_preserves_live_revision(parent, expected_deleted):
    repo = _GuardedDeleteRepository(parent)

    deleted = repo.delete_embedding("mem-1", expected_fingerprint="fp-cleanup")

    assert deleted is expected_deleted
    select_sql, select_params = repo.cursor.calls[0]
    assert "FROM focus_memories" in select_sql
    assert "FOR UPDATE" in select_sql
    assert select_params == {"memory_id": "mem-1"}
    delete_calls = [call for call in repo.cursor.calls if call[0].startswith("DELETE FROM")]
    if expected_deleted:
        assert delete_calls == [
            (
                "DELETE FROM focus_memory_embeddings WHERE memory_id = %(memory_id)s",
                {"memory_id": "mem-1"},
            )
        ]
    else:
        assert delete_calls == []

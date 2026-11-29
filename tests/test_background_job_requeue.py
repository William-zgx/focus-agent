from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from focus_agent.memory.models import (
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemoryVisibility,
    MemoryWriteRequest,
)
from focus_agent.memory.service import MemoryService
from focus_agent.repositories.postgres_schema import _MIGRATIONS, SCHEMA_VERSION
from focus_agent.services.coordination import (
    BackgroundJobClaim,
    BackgroundJobSpec,
    InMemoryBackgroundJobDeduperBackend,
    PostgresBackgroundJobDeduperBackend,
)
from focus_agent.storage.namespaces import project_memory_namespace
from tests.test_memory_service import _FakeMemoryRepository


def test_postgres_schema_v20_adds_requeue_requested_column() -> None:
    executed: list[str] = []
    migrations = dict(_MIGRATIONS)

    assert SCHEMA_VERSION == 20
    assert [version for version, _migration in _MIGRATIONS][-2:] == [19, 20]

    migrations[20](lambda sql, params=None: executed.append(sql))

    assert len(executed) == 1
    normalized = " ".join(executed[0].split())
    assert normalized == (
        "ALTER TABLE focus_background_jobs "
        "ADD COLUMN IF NOT EXISTS requeue_requested BOOLEAN NOT NULL DEFAULT FALSE"
    )


def test_in_memory_replace_while_running_coalesces_and_requeues_on_success() -> None:
    backend = InMemoryBackgroundJobDeduperBackend(retry_base_delay_seconds=0.0)
    first_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-1",
        payload={"memory_id": "mem-1", "revision": 1},
        max_attempts=3,
        dedupe_policy="replace",
    )
    second_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-1",
        payload={"memory_id": "mem-1", "revision": 2},
        max_attempts=3,
        dedupe_policy="replace",
    )
    third_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-1",
        payload={"memory_id": "mem-1", "revision": 3},
        max_attempts=3,
        dedupe_policy="replace",
    )

    assert backend.enqueue_job(first_spec) is True
    claimed = backend.claim_next_job(allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0)
    assert claimed is not None
    spec_v1, claim_v1 = claimed
    assert spec_v1.payload == {"memory_id": "mem-1", "revision": 1}
    assert claim_v1.attempt == 1

    # Multiple replace enqueues while running coalesce to the latest payload.
    assert backend.enqueue_job(second_spec) is True
    assert backend.enqueue_job(third_spec) is True
    assert backend.snapshot()["job_running_total"] == 1
    assert backend.claim_next_job(allowed_kinds=("memory_embedding",)) is None

    # Finishing the active claim transitions back to pending instead of succeeded.
    backend.mark_job_claim_succeeded(first_spec.key, claim_v1)
    snapshot = backend.snapshot()
    assert snapshot["job_pending_total"] == 1
    assert snapshot["job_succeeded_total"] == 0
    assert snapshot["job_running_total"] == 0

    reclaimed = backend.claim_next_job(allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0)
    assert reclaimed is not None
    spec_v3, claim_v3 = reclaimed
    assert spec_v3.payload == {"memory_id": "mem-1", "revision": 3}
    assert claim_v3.attempt == 1
    assert claim_v3.claim_token != claim_v1.claim_token

    # Second completion without another replace transitions to succeeded.
    backend.mark_job_claim_succeeded(first_spec.key, claim_v3)
    final_snapshot = backend.snapshot()
    assert final_snapshot["job_succeeded_total"] == 1
    assert final_snapshot["job_pending_total"] == 0
    assert backend.claim_next_job(allowed_kinds=("memory_embedding",)) is None


def test_in_memory_skip_policy_while_running_does_not_requeue() -> None:
    backend = InMemoryBackgroundJobDeduperBackend()
    first_spec = BackgroundJobSpec(
        kind="conversation_title",
        key="chat:conversation_title:thread-1",
        payload={"version": 1},
        dedupe_policy="skip",
    )
    second_spec = BackgroundJobSpec(
        kind="conversation_title",
        key="chat:conversation_title:thread-1",
        payload={"version": 2},
        dedupe_policy="skip",
    )

    assert backend.enqueue_job(first_spec) is True
    claimed = backend.claim_next_job(allowed_kinds=("conversation_title",), claim_ttl_seconds=30.0)
    assert claimed is not None
    _, claim = claimed

    assert backend.enqueue_job(second_spec) is False
    backend.mark_job_claim_succeeded(first_spec.key, claim)
    assert backend.snapshot()["job_succeeded_total"] == 1
    assert backend.claim_next_job(allowed_kinds=("conversation_title",)) is None


def test_in_memory_failed_running_job_with_requeue_clears_flag_when_retried() -> None:
    backend = InMemoryBackgroundJobDeduperBackend(retry_base_delay_seconds=0.0)
    first_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-retry",
        payload={"revision": 1},
        max_attempts=3,
        dedupe_policy="replace",
    )
    second_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-retry",
        payload={"revision": 2},
        max_attempts=3,
        dedupe_policy="replace",
    )

    assert backend.enqueue_job(first_spec) is True
    claimed = backend.claim_next_job(allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0)
    assert claimed is not None
    _, claim_v1 = claimed

    assert backend.enqueue_job(second_spec) is True
    backend.mark_job_claim_failed(first_spec.key, claim_v1, "transient error")

    retried = backend.claim_next_job(allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0)
    assert retried is not None
    spec_v2, claim_v2 = retried
    assert spec_v2.payload == {"revision": 2}
    backend.mark_job_claim_succeeded(first_spec.key, claim_v2)

    assert backend.snapshot()["job_succeeded_total"] == 1
    assert backend.claim_next_job(allowed_kinds=("memory_embedding",)) is None


def test_postgres_replace_while_running_coalesces_and_requeues_on_success() -> None:
    executed: list[tuple[str, Any]] = []
    rows: dict[str, dict[str, Any]] = {}

    class FakeCursor:
        def __init__(self) -> None:
            self._result: dict[str, Any] | None = None

        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            normalized = " ".join(sql.split())
            executed.append((normalized, params))
            self._result = None

            if normalized.startswith("INSERT INTO focus_background_jobs"):
                key, kind, payload_jsonb, run_at, max_attempts, dedupe_policy, idemp_key = params
                payload = getattr(payload_jsonb, "obj", payload_jsonb)
                existing = rows.get(key)
                if existing is None:
                    rows[key] = {
                        "job_key": key,
                        "kind": kind,
                        "payload": dict(payload),
                        "run_at": run_at,
                        "max_attempts": max_attempts,
                        "dedupe_policy": dedupe_policy,
                        "idempotency_key": idemp_key,
                        "status": "pending",
                        "attempt": 0,
                        "claimed_by": None,
                        "claimed_until": None,
                        "claim_token": None,
                        "last_error": None,
                        "requeue_requested": False,
                    }
                    self._result = {"job_key": key}
                elif (
                    existing["status"] in {"succeeded", "failed", "released", "dead_lettered"}
                    or dedupe_policy == "replace"
                ):
                    existing["kind"] = kind
                    existing["payload"] = dict(payload)
                    existing["run_at"] = run_at
                    existing["max_attempts"] = max_attempts
                    existing["dedupe_policy"] = dedupe_policy
                    if existing["status"] == "running":
                        existing["requeue_requested"] = True
                    else:
                        existing["status"] = "pending"
                        existing["attempt"] = 0
                        existing["claimed_by"] = None
                        existing["claimed_until"] = None
                        existing["claim_token"] = None
                        existing["last_error"] = None
                        existing["requeue_requested"] = False
                    self._result = {"job_key": key}
                return

            if normalized.startswith("WITH next_job AS"):
                kinds, owner, claim_until, claim_token = params
                for row in rows.values():
                    if (
                        row["kind"] in kinds
                        and row["status"] in {"pending", "retrying"}
                        and row["attempt"] < row["max_attempts"]
                    ):
                        row["status"] = "running"
                        row["requeue_requested"] = False
                        row["attempt"] += 1
                        row["claimed_by"] = owner
                        row["claimed_until"] = claim_until
                        row["claim_token"] = claim_token
                        row["last_error"] = None
                        self._result = dict(row)
                        return
                return

            if (
                "WHEN requeue_requested THEN 'pending'" in normalized
                and "WHERE job_key = %s" in normalized
            ):
                key, owner, claim_token = params
                row = rows.get(key)
                if (
                    row is not None
                    and row["status"] == "running"
                    and row["claimed_by"] == owner
                    and row["claim_token"] == claim_token
                ):
                    if row["requeue_requested"]:
                        row["status"] = "pending"
                        row["requeue_requested"] = False
                        row["attempt"] = 0
                        row["run_at"] = datetime.now(UTC)
                    else:
                        row["status"] = "succeeded"
                        row["requeue_requested"] = False
                    row["claimed_by"] = None
                    row["claimed_until"] = None
                    row["claim_token"] = None
                    row["last_error"] = None

        def fetchone(self) -> dict[str, Any] | None:
            return self._result

    class FakeConnection:
        def __enter__(self) -> FakeConnection:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        def cursor(self) -> FakeCursor:
            return FakeCursor()

    class Provider:
        def connect(self, *, row_factory: Any = None) -> FakeConnection:
            del row_factory
            return FakeConnection()

    backend = PostgresBackgroundJobDeduperBackend(
        "postgresql://example",
        owner="worker-pg",
        connection_provider=Provider(),
    )
    spec_v1 = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-pg-1",
        payload={"memory_id": "mem-pg-1", "revision": 1},
        max_attempts=3,
        dedupe_policy="replace",
    )
    spec_v2 = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-pg-1",
        payload={"memory_id": "mem-pg-1", "revision": 2},
        max_attempts=3,
        dedupe_policy="replace",
    )

    assert backend.enqueue_job(spec_v1) is True
    claimed_v1 = backend.claim_next_job(allowed_kinds=("memory_embedding",))
    assert claimed_v1 is not None
    claimed_spec_v1, claim_v1 = claimed_v1
    assert claimed_spec_v1.payload == {"memory_id": "mem-pg-1", "revision": 1}

    assert backend.enqueue_job(spec_v2) is True
    assert rows[spec_v1.key]["status"] == "running"
    assert rows[spec_v1.key]["requeue_requested"] is True
    assert rows[spec_v1.key]["payload"] == {"memory_id": "mem-pg-1", "revision": 2}

    backend.mark_job_claim_succeeded(spec_v1.key, claim_v1)
    assert rows[spec_v1.key]["status"] == "pending"
    assert rows[spec_v1.key]["requeue_requested"] is False
    assert rows[spec_v1.key]["attempt"] == 0
    assert rows[spec_v1.key]["claimed_by"] is None
    assert rows[spec_v1.key]["claimed_until"] is None
    assert rows[spec_v1.key]["claim_token"] is None
    assert rows[spec_v1.key]["last_error"] is None

    claimed_v2 = backend.claim_next_job(allowed_kinds=("memory_embedding",))
    assert claimed_v2 is not None
    claimed_spec_v2, claim_v2 = claimed_v2
    assert claimed_spec_v2.payload == {"memory_id": "mem-pg-1", "revision": 2}
    assert claim_v2.attempt == 1

    backend.mark_job_claim_succeeded(spec_v1.key, claim_v2)
    assert rows[spec_v1.key]["status"] == "succeeded"

    enqueue_sql = next(
        sql for sql, _ in executed if sql.startswith("INSERT INTO focus_background_jobs")
    )
    assert "requeue_requested = CASE WHEN focus_background_jobs.status = 'running' THEN TRUE" in (
        enqueue_sql
    )
    assert "OR EXCLUDED.dedupe_policy = 'replace'" in enqueue_sql
    assert "AND focus_background_jobs.status != 'running'" not in enqueue_sql

    succeed_sql = next(
        sql
        for sql, _ in executed
        if "WHEN requeue_requested THEN 'pending'" in sql and "WHERE job_key = %s" in sql
    )
    assert "requeue_requested = FALSE" in succeed_sql
    assert "attempt = CASE WHEN requeue_requested THEN 0 ELSE attempt END" in succeed_sql
    assert "run_at = CASE WHEN requeue_requested THEN now() ELSE run_at END" in succeed_sql
    assert "claimed_by = NULL" in succeed_sql
    assert "claimed_until = NULL" in succeed_sql
    assert "claim_token = NULL" in succeed_sql
    assert "last_error = NULL" in succeed_sql


def test_in_memory_failed_final_attempt_with_requeue_resets_job() -> None:
    backend = InMemoryBackgroundJobDeduperBackend(retry_base_delay_seconds=0.0)
    first_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-final-retry",
        payload={"revision": 1},
        max_attempts=3,
        dedupe_policy="replace",
    )
    replacement_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key=first_spec.key,
        payload={"revision": 2},
        max_attempts=3,
        dedupe_policy="replace",
    )

    assert backend.enqueue_job(first_spec) is True
    for attempt in (1, 2):
        claimed = backend.claim_next_job(
            allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0
        )
        assert claimed is not None
        _, claim = claimed
        assert claim.attempt == attempt
        backend.mark_job_claim_failed(first_spec.key, claim, f"transient {attempt}")

    final_claimed = backend.claim_next_job(
        allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0
    )
    assert final_claimed is not None
    _, final_claim = final_claimed
    assert final_claim.attempt == 3

    assert backend.enqueue_job(replacement_spec) is True
    backend.mark_job_claim_failed(first_spec.key, final_claim, "final error")

    job = backend._jobs[first_spec.key]
    assert job.status == "pending"
    assert job.attempt == 0
    assert job.requeue_requested is False
    assert job.claim is None
    assert job.claimed_until == 0.0
    assert job.last_error is None
    assert job.last_failed_at == 0.0
    assert job.dead_lettered_at == 0.0
    snapshot = backend.snapshot()
    assert snapshot["job_pending_total"] == 1
    assert snapshot["job_retrying_total"] == 0
    assert snapshot["job_dead_lettered_total"] == 0

    backend.mark_job_claim_succeeded(first_spec.key, final_claim)
    assert backend.snapshot()["job_pending_total"] == 1

    reclaimed = backend.claim_next_job(allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0)
    assert reclaimed is not None
    replacement, replacement_claim = reclaimed
    assert replacement.payload == {"revision": 2}
    assert replacement_claim.attempt == 1
    assert replacement_claim.claim_token != final_claim.claim_token


def test_postgres_failed_final_attempt_with_requeue_resets_job() -> None:
    executed: list[tuple[str, Any]] = []

    class FakeCursor:
        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((" ".join(sql.split()), params))

    class FakeConnection:
        def __enter__(self) -> FakeConnection:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        def cursor(self) -> FakeCursor:
            return FakeCursor()

    class Provider:
        def connect(self, *, row_factory: Any = None) -> FakeConnection:
            del row_factory
            return FakeConnection()

    backend = PostgresBackgroundJobDeduperBackend(
        "postgresql://example",
        owner="worker-pg",
        connection_provider=Provider(),
    )
    key = "memory:memory_embedding:mem-pg-final-retry"
    # requeue_requested represents a replacement enqueued during attempt 3/3.
    final_claim = BackgroundJobClaim(claim_token="claim-3", owner="worker-pg", attempt=3)

    backend.mark_job_claim_failed(key, final_claim, "final error")

    statement = executed[0][0]
    assert "WHEN requeue_requested THEN 'pending'" in statement
    assert statement.index("WHEN requeue_requested THEN 'pending'") < statement.index(
        "WHEN attempt >= max_attempts THEN 'dead_lettered'"
    )
    assert "requeue_requested = FALSE" in statement
    assert "attempt = CASE WHEN requeue_requested THEN 0 ELSE attempt END" in statement
    assert (
        "run_at = CASE WHEN requeue_requested THEN now() WHEN attempt >= max_attempts THEN run_at"
    ) in statement
    assert "last_error = CASE WHEN requeue_requested THEN NULL ELSE %s END" in statement
    assert "last_failed_at = CASE WHEN requeue_requested THEN NULL ELSE now() END" in statement
    assert (
        "dead_lettered_at = CASE WHEN requeue_requested THEN NULL "
        "WHEN attempt >= max_attempts THEN COALESCE(dead_lettered_at, now()) ELSE NULL END"
    ) in statement
    assert "claimed_by = NULL" in statement
    assert "claimed_until = NULL" in statement
    assert "claim_token = NULL" in statement
    assert "WHERE job_key = %s AND claimed_by = %s AND claim_token = %s" in statement
    assert "AND status = 'running'" in statement
    assert executed[0][1][2:] == ("final error", key, "worker-pg", "claim-3")


def test_in_memory_expired_final_attempt_with_requeue_resets_job() -> None:
    backend = InMemoryBackgroundJobDeduperBackend(retry_base_delay_seconds=0.0)
    first_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key="memory:memory_embedding:mem-final-expiry",
        payload={"revision": 1},
        max_attempts=1,
        dedupe_policy="replace",
    )
    replacement_spec = BackgroundJobSpec(
        kind="memory_embedding",
        key=first_spec.key,
        payload={"revision": 2},
        max_attempts=1,
        dedupe_policy="replace",
    )

    assert backend.enqueue_job(first_spec) is True
    final_claimed = backend.claim_next_job(
        allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0
    )
    assert final_claimed is not None
    _, final_claim = final_claimed
    assert final_claim.attempt == 1

    assert backend.enqueue_job(replacement_spec) is True
    job = backend._jobs[first_spec.key]
    job.claimed_until = 0.0

    reclaimed = backend.claim_next_job(allowed_kinds=("memory_embedding",), claim_ttl_seconds=30.0)
    assert reclaimed is not None
    replacement, replacement_claim = reclaimed
    assert replacement.payload == {"revision": 2}
    assert replacement_claim.attempt == 1
    assert replacement_claim.claim_token != final_claim.claim_token
    assert job.status == "running"
    assert job.attempt == 1
    assert job.requeue_requested is False
    assert job.claim == replacement_claim
    assert job.last_error is None
    assert job.last_failed_at == 0.0
    assert job.dead_lettered_at == 0.0
    snapshot = backend.snapshot()
    assert snapshot["job_running_total"] == 1
    assert snapshot["job_pending_total"] == 0
    assert snapshot["job_retrying_total"] == 0
    assert snapshot["job_dead_lettered_total"] == 0

    backend.mark_job_claim_succeeded(first_spec.key, final_claim)
    backend.mark_job_claim_failed(first_spec.key, final_claim, "stale failure")
    assert job.status == "running"
    assert job.claim == replacement_claim

    backend.mark_job_claim_succeeded(first_spec.key, replacement_claim)
    assert backend.snapshot()["job_succeeded_total"] == 1


def test_postgres_expired_final_attempt_with_requeue_resets_job() -> None:
    executed: list[tuple[str, Any]] = []

    class FakeCursor:
        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((" ".join(sql.split()), params))

        def fetchone(self) -> None:
            return None

    class FakeConnection:
        def __enter__(self) -> FakeConnection:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        def cursor(self) -> FakeCursor:
            return FakeCursor()

    class Provider:
        def connect(self, *, row_factory: Any = None) -> FakeConnection:
            del row_factory
            return FakeConnection()

    backend = PostgresBackgroundJobDeduperBackend(
        "postgresql://example",
        owner="worker-pg",
        connection_provider=Provider(),
    )

    # The expired row is on attempt 1/1 with requeue_requested set by its replacement.
    assert backend.claim_next_job(allowed_kinds=("memory_embedding",)) is None

    statement = executed[0][0]
    assert "WHEN requeue_requested THEN 'pending'" in statement
    assert statement.index("WHEN requeue_requested THEN 'pending'") < statement.index(
        "WHEN attempt >= max_attempts THEN 'dead_lettered'"
    )
    assert "requeue_requested = FALSE" in statement
    assert "attempt = CASE WHEN requeue_requested THEN 0 ELSE attempt END" in statement
    assert (
        "run_at = CASE WHEN requeue_requested THEN now() WHEN attempt >= max_attempts THEN run_at"
    ) in statement
    assert "last_error = CASE WHEN requeue_requested THEN NULL" in statement
    assert "last_failed_at = CASE WHEN requeue_requested THEN NULL ELSE now() END" in statement
    assert (
        "dead_lettered_at = CASE WHEN requeue_requested THEN NULL "
        "WHEN attempt >= max_attempts THEN COALESCE(dead_lettered_at, now()) ELSE NULL END"
    ) in statement
    assert "claimed_by = NULL" in statement
    assert "claimed_until = NULL" in statement
    assert "claim_token = NULL" in statement
    assert "WHERE status = 'running' AND claimed_until <= now()" in statement


def test_memory_service_enqueue_returns_actual_boolean_and_falls_back_when_rejected(
    monkeypatch,
) -> None:
    monkeypatch.setenv("FOCUS_AGENT_MEMORY_EMBED_ASYNC", "true")
    repo = _FakeMemoryRepository()
    sync_calls: list[str] = []

    class RecordingEmbeddingService:
        provider = SimpleNamespace(model_id="embed-test")

        def ensure_embedding(self, record: MemoryRecord) -> dict[str, str]:
            sync_calls.append(record.memory_id)
            return {"status": "written"}

    class RejectingJobBackend:
        def enqueue_job(self, spec: BackgroundJobSpec) -> bool:
            del spec
            return False

    service = MemoryService(
        repository=repo,
        embedding_service=RecordingEmbeddingService(),
        coordination_backend=SimpleNamespace(job_deduper=RejectingJobBackend()),
    )

    decision = service.upsert_request(
        MemoryWriteRequest(
            kind=MemoryKind.PROJECT_FACT,
            scope=MemoryScope.PROJECT,
            visibility=MemoryVisibility.SHARED,
            namespace=project_memory_namespace("proj-1"),
            content="Fallback sync when enqueue_job returns False.",
            summary="Fallback sync",
            root_thread_id="root-1",
        )
    )

    assert decision.memory_id is not None
    assert sync_calls == [decision.memory_id]
    assert repo.records[decision.memory_id].embedding_status == "ready"

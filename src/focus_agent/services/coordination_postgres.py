from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.rows import dict_row

from ..security.rate_limit import RateLimitResult
from ..storage.postgres import PostgresConnectionProvider


class _PostgresCoordinationBackend:
    """Shared Postgres connection helper for coordination backends."""

    def __init__(
        self,
        database_uri: str,
        *,
        connection_provider: PostgresConnectionProvider | None = None,
    ) -> None:
        self.database_uri = database_uri
        self.connection_provider = connection_provider

    def _connect(self):
        if self.connection_provider is not None:
            return self.connection_provider.connect(row_factory=dict_row)
        return psycopg.connect(self.database_uri, row_factory=dict_row)


class PostgresRateLimitBackend(_PostgresCoordinationBackend):
    """Postgres-backed fixed-window rate limit buckets shared across workers."""

    def check(self, *, key: str, limit: int, window_seconds: float = 60.0) -> RateLimitResult:
        if limit <= 0:
            return RateLimitResult(allowed=True, remaining=0, retry_after_seconds=0.0)
        window = max(float(window_seconds or 0.0), 0.001)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH upsert AS (
                        INSERT INTO focus_rate_limit_buckets (
                            bucket_key,
                            token_count,
                            window_start,
                            updated_at
                        )
                        VALUES (%s, 1, now(), now())
                        ON CONFLICT (bucket_key) DO UPDATE SET
                            token_count = CASE
                                WHEN focus_rate_limit_buckets.window_start <= now() - (%s * interval '1 second')
                                    THEN 1
                                WHEN focus_rate_limit_buckets.token_count <= %s
                                    THEN focus_rate_limit_buckets.token_count + 1
                                ELSE focus_rate_limit_buckets.token_count
                            END,
                            window_start = CASE
                                WHEN focus_rate_limit_buckets.window_start <= now() - (%s * interval '1 second')
                                    THEN now()
                                ELSE focus_rate_limit_buckets.window_start
                            END,
                            updated_at = now()
                        RETURNING
                            token_count,
                            EXTRACT(EPOCH FROM (
                                window_start + (%s * interval '1 second') - now()
                            )) AS retry_after_seconds
                    )
                    SELECT token_count, retry_after_seconds FROM upsert
                    """,
                    (key, window, limit, window, window),
                )
                row = cur.fetchone() or {}
        token_count = int(row.get("token_count") or 0)
        allowed = token_count <= limit
        retry_after = 0.0 if allowed else max(0.0, float(row.get("retry_after_seconds") or 0.0))
        return RateLimitResult(
            allowed=allowed,
            remaining=max(0, limit - token_count) if allowed else 0,
            retry_after_seconds=retry_after,
        )


class PostgresThreadTurnLockBackend(_PostgresCoordinationBackend):
    """Postgres-backed thread turn locks with owner heartbeat and TTL expiry."""

    @staticmethod
    def _lock_key(thread_id: str) -> str:
        return f"thread_turn:{thread_id}"

    @staticmethod
    def _expires_at(ttl_seconds: float) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=max(float(ttl_seconds or 0.0), 0.001))

    def acquire_thread_turn(self, *, thread_id: str, owner: str, ttl_seconds: float) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO focus_runtime_locks (
                        lock_key,
                        lock_type,
                        owner,
                        acquired_at,
                        heartbeat_at,
                        expires_at,
                        metadata
                    )
                    VALUES (%s, 'thread_turn', %s, now(), now(), %s, '{}'::jsonb)
                    ON CONFLICT (lock_key) DO UPDATE SET
                        owner = EXCLUDED.owner,
                        lock_type = EXCLUDED.lock_type,
                        acquired_at = now(),
                        heartbeat_at = now(),
                        expires_at = EXCLUDED.expires_at,
                        metadata = EXCLUDED.metadata
                    WHERE focus_runtime_locks.owner = EXCLUDED.owner
                       OR focus_runtime_locks.expires_at <= now()
                    RETURNING owner
                    """,
                    (self._lock_key(thread_id), owner, self._expires_at(ttl_seconds)),
                )
                return cur.fetchone() is not None

    def heartbeat_thread_turn(self, *, thread_id: str, owner: str, ttl_seconds: float) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE focus_runtime_locks
                    SET heartbeat_at = now(), expires_at = %s
                    WHERE lock_key = %s
                      AND lock_type = 'thread_turn'
                      AND owner = %s
                      AND expires_at > now()
                    RETURNING owner
                    """,
                    (self._expires_at(ttl_seconds), self._lock_key(thread_id), owner),
                )
                return cur.fetchone() is not None

    def release_thread_turn(self, *, thread_id: str, owner: str) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM focus_runtime_locks
                    WHERE lock_key = %s
                      AND lock_type = 'thread_turn'
                      AND owner = %s
                    """,
                    (self._lock_key(thread_id), owner),
                )


__all__ = [
    "PostgresRateLimitBackend",
    "PostgresThreadTurnLockBackend",
    "_PostgresCoordinationBackend",
]

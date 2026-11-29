from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

from ..core.repo_call import has_repo_method
from ..repositories.memory_repository import MemoryRecordStaleError
from .dedupe import memory_fingerprint
from .embedding_cleanup import (
    MemoryEmbeddingCleanupError,
    delete_embedding_artifacts,
    is_embedding_ready_result,
    is_memory_forgotten,
    is_memory_redacted,
    update_memory_embedding_status,
)
from .models import MemoryAuditEvent, MemoryRecord, MemoryWriteDecisionStatus

logger = logging.getLogger(__name__)


class MemoryEmbeddingWorker:
    def __init__(self, *, repository: Any, embedding_service: Any) -> None:
        self.repository = repository
        self.embedding_service = embedding_service

    def process_payload(
        self,
        *,
        memory_id: str,
        namespace: tuple[str, ...],
        attempt: int = 1,
        max_attempts: int = 3,
    ) -> None:
        record = self._get_record(memory_id)
        if record is None:
            raise ValueError(f"memory record not found: {memory_id}")
        if tuple(record.namespace) != tuple(namespace):
            raise ValueError(f"memory namespace mismatch: {memory_id}")
        if is_memory_forgotten(record):
            self._delete_stale_embedding(record)
            return
        if is_memory_redacted(record):
            self._delete_stale_embedding(record)
            self._set_embedding_status(record, "failed", reason="sensitive_content_redacted")
            self._append_audit_event(
                record,
                action="embedding_skipped",
                decision=MemoryWriteDecisionStatus.SKIPPED,
                reason="sensitive_content_redacted",
                data={"embedding_status": "failed", "redacted": True},
            )
            return

        try:
            result = self.embedding_service.ensure_embedding(record)
        except Exception as exc:
            if int(attempt) >= int(max_attempts):
                if not isinstance(exc, MemoryEmbeddingCleanupError):
                    try:
                        self._set_embedding_status(
                            record,
                            "failed",
                            reason="embedding_failed",
                            raise_on_stale=False,
                        )
                    except MemoryEmbeddingCleanupError:
                        logger.warning(
                            "failed to clean embedding artifacts while marking memory_id=%s failed",
                            record.memory_id,
                            exc_info=True,
                        )
                self._append_audit_event(
                    record,
                    action="embedding_failed",
                    decision=MemoryWriteDecisionStatus.FAILED,
                    reason="embedding_failed",
                    data={
                        "attempt": int(attempt),
                        "max_attempts": int(max_attempts),
                        "error": str(exc)[:4000],
                    },
                )
            raise

        status = str(result.get("status") if isinstance(result, dict) else "")
        reason = str(result.get("reason") if isinstance(result, dict) else "")
        if status == "stale":
            raise MemoryRecordStaleError(record.memory_id)
        if status == "rejected":
            return
        if is_embedding_ready_result(result):
            self._set_embedding_status(record, "ready", reason=status or "embedding_ready")
            return
        if status == "skipped":
            logger.info(
                "memory embedding skipped without marking ready",
                extra={"memory_id": record.memory_id, "reason": reason},
            )
            return
        raise RuntimeError(f"memory embedding was not written: {result!r}")

    def _get_record(self, memory_id: str) -> MemoryRecord | None:
        if not has_repo_method(self.repository, "get_record"):
            raise RuntimeError("memory repository does not support get_record")
        return self.repository.get_record(memory_id)

    def _set_embedding_status(
        self,
        record: MemoryRecord,
        status: str,
        *,
        reason: str,
        raise_on_stale: bool = True,
    ) -> None:
        provider = getattr(self.embedding_service, "provider", None)
        updated = update_memory_embedding_status(
            self.repository,
            record,
            status,
            model_id=getattr(provider, "model_id", None),
            retrieval_index=getattr(self.embedding_service, "retrieval_index", None),
            raise_on_stale=raise_on_stale,
            ignore_cleanup_errors=False,
            reason=reason,
        )
        if not updated:
            logger.info(
                "memory embedding status update skipped for protected memory",
                extra={
                    "memory_id": record.memory_id,
                    "status": status,
                    "reason": reason,
                },
            )

    def _delete_stale_embedding(self, record: MemoryRecord) -> None:
        delete_embedding_artifacts(
            self.repository,
            record.memory_id,
            expected_fingerprint=record.fingerprint or memory_fingerprint(record),
            purge_stale=True,
            retrieval_index=getattr(self.embedding_service, "retrieval_index", None),
        )

    def _append_audit_event(
        self,
        record: MemoryRecord,
        *,
        action: str,
        decision: MemoryWriteDecisionStatus,
        reason: str,
        data: dict[str, object],
    ) -> None:
        if not has_repo_method(self.repository, "append_audit_event"):
            return
        event = MemoryAuditEvent(
            event_id=str(uuid4()),
            action=action,
            decision=decision,
            memory_id=record.memory_id,
            actor="memory_embedding_worker",
            reason=reason,
            namespace=record.namespace,
            user_id=record.user_id,
            root_thread_id=record.root_thread_id,
            source_thread_id=record.source_thread_id,
            source_branch_id=record.source_branch_id,
            data=data,
        )
        self.repository.append_audit_event(event)


__all__ = ["MemoryEmbeddingWorker"]

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime

from ..core.repo_call import has_repo_method
from ..repositories.memory_repository import MemoryRecordStaleError
from .dedupe import memory_fingerprint
from .embedding_repository_adapter import _supports_kwarg
from .models import MemoryRecord, MemoryStatus

logger = logging.getLogger(__name__)


class MemoryEmbeddingCleanupError(RuntimeError):
    pass


def is_memory_redacted(record: MemoryRecord) -> bool:
    return any(str(tag).casefold() == "redacted" for tag in record.tags)


def is_memory_forgotten(record: MemoryRecord) -> bool:
    return record.status == MemoryStatus.FORGOTTEN or record.deleted_at is not None


def is_embedding_ready_result(result: object) -> bool:
    if not isinstance(result, Mapping):
        return False
    status = str(result.get("status") or "")
    if status == "written":
        return True
    return status == "skipped" and str(result.get("reason") or "") == "content_hash_match"


def delete_embedding_artifacts(
    repository: object,
    memory_id: str,
    *,
    retrieval_index: object | None = None,
    expected_fingerprint: str | None = None,
    purge_stale: bool = False,
) -> None:
    def current_live_fingerprint() -> str | None:
        if not has_repo_method(repository, "get_record"):
            return None
        current = repository.get_record(memory_id)
        if (
            current is None
            or current.status != MemoryStatus.ACTIVE
            or is_memory_forgotten(current)
            or is_memory_redacted(current)
        ):
            return None
        return current.fingerprint or memory_fingerprint(current)

    errors: list[Exception] = []
    try:
        deleter = None
        if has_repo_method(repository, "delete_embedding"):
            deleter = repository.delete_embedding
        elif has_repo_method(repository, "delete_memory_embedding"):
            deleter = repository.delete_memory_embedding
        if deleter is not None:
            kwargs: dict[str, object] = {}
            if expected_fingerprint is not None and _supports_kwarg(
                deleter, "expected_fingerprint"
            ):
                kwargs["expected_fingerprint"] = expected_fingerprint
            deleter(memory_id, **kwargs)
    except Exception as exc:  # noqa: BLE001
        errors.append(exc)
    if retrieval_index is not None:
        try:
            kwargs = {}
            if (
                expected_fingerprint is not None
                and purge_stale
                and not _supports_kwarg(retrieval_index.delete, "expected_fingerprint")
            ):
                raise RuntimeError("retrieval index does not support guarded protected cleanup")
            if expected_fingerprint is not None and _supports_kwarg(
                retrieval_index.delete, "expected_fingerprint"
            ):
                kwargs["expected_fingerprint"] = expected_fingerprint
                if _supports_kwarg(retrieval_index.delete, "live_fingerprint"):
                    kwargs["live_fingerprint"] = current_live_fingerprint
                    if purge_stale and _supports_kwarg(retrieval_index.delete, "purge_stale"):
                        kwargs["purge_stale"] = True
            retrieval_index.delete(
                collection="focus_memory",
                doc_id=f"memory:{memory_id}",
                **kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    if errors:
        raise MemoryEmbeddingCleanupError(
            f"failed to delete embedding artifacts for {memory_id}: {errors}"
        )


def _cleanup_embedding_artifacts(
    repository: object,
    memory_id: str,
    *,
    retrieval_index: object | None = None,
    expected_fingerprint: str | None = None,
    purge_stale: bool = False,
    ignore_errors: bool = False,
) -> None:
    try:
        delete_embedding_artifacts(
            repository,
            memory_id,
            retrieval_index=retrieval_index,
            expected_fingerprint=expected_fingerprint,
            purge_stale=purge_stale,
        )
    except Exception:  # noqa: BLE001
        if not ignore_errors:
            raise
        logger.warning("failed to clean memory embedding artifacts", exc_info=True)


def handle_embedding_status_rejected(
    repository: object,
    record: MemoryRecord,
    *,
    retrieval_index: object | None = None,
    raise_on_stale: bool = False,
    ignore_cleanup_errors: bool = False,
) -> None:
    current = (
        repository.get_record(record.memory_id)
        if has_repo_method(repository, "get_record")
        else None
    )
    if current is None or is_memory_forgotten(current):
        _cleanup_embedding_artifacts(
            repository,
            record.memory_id,
            retrieval_index=retrieval_index,
            expected_fingerprint=record.fingerprint or memory_fingerprint(record),
            purge_stale=True,
            ignore_errors=ignore_cleanup_errors,
        )
        return
    if raise_on_stale:
        raise MemoryRecordStaleError(record.memory_id)


def update_memory_embedding_status(
    repository: object,
    record: MemoryRecord,
    status: str,
    *,
    model_id: str | None = None,
    retrieval_index: object | None = None,
    raise_on_stale: bool = False,
    ignore_cleanup_errors: bool = False,
    reason: str | None = None,
) -> bool:
    now = datetime.now(UTC)
    if has_repo_method(repository, "update_record_embedding_status"):
        updater = repository.update_record_embedding_status
        kwargs: dict[str, object] = {
            "memory_id": record.memory_id,
            "status": status,
            "model_id": model_id,
            "updated_at": now,
        }
        if _supports_kwarg(updater, "expected_fingerprint"):
            kwargs["expected_fingerprint"] = record.fingerprint or memory_fingerprint(record)
        updated = bool(updater(**kwargs))
        if not updated:
            handle_embedding_status_rejected(
                repository,
                record,
                retrieval_index=retrieval_index,
                raise_on_stale=raise_on_stale,
                ignore_cleanup_errors=ignore_cleanup_errors,
            )
        return updated

    if has_repo_method(repository, "get_record"):
        current = repository.get_record(record.memory_id)
        if current is None or is_memory_forgotten(current):
            _cleanup_embedding_artifacts(
                repository,
                record.memory_id,
                retrieval_index=retrieval_index,
                expected_fingerprint=record.fingerprint or memory_fingerprint(record),
                purge_stale=True,
                ignore_errors=ignore_cleanup_errors,
            )
            return False
    else:
        current = record

    if is_memory_forgotten(current):
        _cleanup_embedding_artifacts(
            repository,
            record.memory_id,
            retrieval_index=retrieval_index,
            expected_fingerprint=record.fingerprint or memory_fingerprint(record),
            purge_stale=True,
            ignore_errors=ignore_cleanup_errors,
        )
        return False

    if not has_repo_method(repository, "upsert_record"):
        logger.warning(
            "memory embedding status update skipped",
            extra={"memory_id": record.memory_id, "status": status, "reason": reason},
        )
        return False

    logger.debug("using legacy whole-record embedding status update")
    repository.upsert_record(
        current.model_copy(
            update={
                "embedding_status": status,
                "embedding_model_id": model_id,
                "embedding_updated_at": now,
                "updated_at": now,
            }
        )
    )
    return True


__all__ = [
    "MemoryEmbeddingCleanupError",
    "delete_embedding_artifacts",
    "handle_embedding_status_rejected",
    "is_embedding_ready_result",
    "is_memory_forgotten",
    "is_memory_redacted",
    "update_memory_embedding_status",
]

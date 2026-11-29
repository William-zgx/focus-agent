from __future__ import annotations

import inspect
from dataclasses import dataclass

from ..core.repo_call import has_repo_method


@dataclass(frozen=True, slots=True)
class MemoryEmbeddingPayload:
    memory_id: str
    namespace: tuple[str, ...]
    provider_id: str
    model_id: str
    dimensions: int
    content_hash: str
    embedding: list[float]
    metadata: dict[str, object]
    fingerprint: str | None = None


def _supports_kwarg(fn: object, name: str) -> bool:
    if not callable(fn):
        return False
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        or (
            param.name == name
            and param.kind
            in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }
        )
        for param in params
    )


def _existing_memory_embedding_content_hash(
    repository: object | None,
    *,
    memory_id: str,
    namespace: tuple[str, ...],
    provider_id: str,
    model_id: str,
) -> str | None:
    if repository is None:
        return None

    if has_repo_method(repository, "get_embedding_metadata"):
        getter = repository.get_embedding_metadata
        if _supports_kwarg(getter, "provider_id") and _supports_kwarg(getter, "model_id"):
            return _metadata_content_hash(
                getter(memory_id, provider_id=provider_id, model_id=model_id)
            )

    if has_repo_method(repository, "list_embedding_metadata"):
        lister = repository.list_embedding_metadata
        accepts_kwargs = _supports_kwarg(lister, "namespace")
        offset = 0
        batch_size = 500
        while True:
            if accepts_kwargs:
                rows = lister(
                    namespace=namespace,
                    provider_id=provider_id,
                    model_id=model_id,
                    limit=batch_size,
                    offset=offset,
                )
            else:
                from ..repositories.memory_repository import MemoryEmbeddingListQuery

                rows = lister(
                    MemoryEmbeddingListQuery(
                        namespace=namespace,
                        provider_id=provider_id,
                        model_id=model_id,
                        limit=batch_size,
                        offset=offset,
                    )
                )
            if not rows:
                return None
            for row in rows:
                if getattr(row, "memory_id", None) == memory_id or (
                    isinstance(row, dict) and row.get("memory_id") == memory_id
                ):
                    return _metadata_content_hash(row)
            if len(rows) < batch_size:
                return None
            offset += batch_size

    for method_name in ("get_embedding_metadata", "get_memory_embedding"):
        if not has_repo_method(repository, method_name):
            continue
        getter = getattr(repository, method_name)
        kwargs: dict[str, object] = {}
        if _supports_kwarg(getter, "provider_id"):
            kwargs["provider_id"] = provider_id
        if _supports_kwarg(getter, "model_id"):
            kwargs["model_id"] = model_id
        if kwargs:
            return _metadata_content_hash(getter(memory_id, **kwargs))
        return _metadata_content_hash(getter(memory_id))

    return None


def _upsert_kwargs(payload: MemoryEmbeddingPayload, fn: object) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "memory_id": payload.memory_id,
        "namespace": payload.namespace,
        "provider_id": payload.provider_id,
        "model_id": payload.model_id,
        "dimensions": payload.dimensions,
        "content_hash": payload.content_hash,
        "embedding": payload.embedding,
        "metadata": dict(payload.metadata),
    }
    if _supports_kwarg(fn, "expected_fingerprint"):
        kwargs["expected_fingerprint"] = payload.fingerprint
    return kwargs


def _upsert_memory_embedding(repository: object, payload: MemoryEmbeddingPayload) -> bool:
    if has_repo_method(repository, "upsert_embedding"):
        fn = repository.upsert_embedding
        fn(**_upsert_kwargs(payload, fn))
        return True

    if has_repo_method(repository, "upsert_memory_embedding"):
        fn = repository.upsert_memory_embedding
        if _supports_kwarg(fn, "memory_id"):
            fn(**_upsert_kwargs(payload, fn))
        else:
            fn(payload)
        return True

    return False


def _metadata_content_hash(metadata: object | None) -> str | None:
    if metadata is None:
        return None
    if isinstance(metadata, dict):
        value = metadata.get("content_hash")
    else:
        value = getattr(metadata, "content_hash", None)
    return str(value) if value is not None else None


__all__ = ["MemoryEmbeddingPayload"]

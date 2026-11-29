from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

from .models import MemoryKind, MemoryRecord, MemoryScope, MemoryWriteRequest
from .text import has_correction_signal, memory_text_terms, normalize_memory_text


def memory_fingerprint(record: MemoryWriteRequest | MemoryRecord) -> str:
    payload = {
        "kind": record.kind.value,
        "scope": record.scope.value,
        "visibility": record.visibility.value,
        "namespace": list(record.namespace),
        "content": record.content,
        "summary": record.summary,
        "tags": sorted(record.tags),
        "evidence_refs": sorted(record.evidence_refs),
        "source_thread_id": record.source_thread_id,
        "source_branch_id": record.source_branch_id,
        "root_thread_id": record.root_thread_id,
        "user_id": record.user_id,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def memory_semantic_key(record: MemoryWriteRequest | MemoryRecord) -> str:
    payload = {
        "kind": record.kind.value,
        "anchor": _semantic_anchor(record),
        "gist": normalize_memory_text(record.summary or record.content),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def memory_resolution_key(record: MemoryWriteRequest | MemoryRecord) -> str:
    if record.kind == MemoryKind.USER_PREFERENCE:
        topic = user_preference_topic(record.summary or record.content)
        if topic:
            user_anchor = record.user_id or _namespace_anchor(record.namespace)
            return f"user_preference:{user_anchor}:{topic}"
    return record.semantic_key or memory_semantic_key(record)


def user_preference_topic(text: str) -> str | None:
    lowered = (text or "").casefold()
    if any(token in lowered for token in ("中文", "英文", "chinese", "english")):
        return "response_language"
    if "emoji" in lowered or "表情" in text:
        return "emoji_style"
    if any(
        token in lowered for token in ("简洁", "详细", "concise", "brief", "verbose", "detailed")
    ):
        return "verbosity"
    if "请叫我" in text or "call me" in lowered:
        return "addressing"
    return None


def merge_duplicate_records(existing: MemoryRecord, incoming: MemoryWriteRequest) -> MemoryRecord:
    now = datetime.now(UTC)
    existing_updated_at = (
        existing.updated_at
        if existing.updated_at.tzinfo is not None
        else existing.updated_at.replace(tzinfo=UTC)
    )
    next_updated_at = max(now, existing_updated_at + timedelta(microseconds=1))
    next_content = incoming.content or existing.content
    next_summary = incoming.summary or existing.summary
    existing_tags = list(existing.tags)
    incoming_redacted = any(str(tag).casefold() == "redacted" for tag in incoming.tags)
    replaced_with_clean = (
        not incoming_redacted
        and (
            (bool(incoming.content) and incoming.content != existing.content)
            or (bool(incoming.summary) and incoming.summary != existing.summary)
        )
        and "[redacted]" not in next_content
        and "[redacted]" not in next_summary
    )
    if replaced_with_clean:
        existing_tags = [tag for tag in existing_tags if str(tag).casefold() != "redacted"]
    merged = existing.model_copy(
        update={
            "content": next_content,
            "summary": next_summary,
            "tags": sorted(set(existing_tags) | set(incoming.tags)),
            "evidence_refs": sorted(set(existing.evidence_refs) | set(incoming.evidence_refs)),
            "confidence": max(
                value for value in [existing.confidence, incoming.confidence] if value is not None
            )
            if existing.confidence is not None or incoming.confidence is not None
            else None,
            "importance": max(existing.importance, incoming.importance),
            "promoted_to_main": existing.promoted_to_main or incoming.promoted_to_main,
            "updated_at": next_updated_at,
        }
    )
    if incoming.semantic_key:
        merged.semantic_key = incoming.semantic_key
    elif existing.semantic_key and existing.semantic_key != memory_semantic_key(existing):
        merged.semantic_key = existing.semantic_key
    else:
        merged.semantic_key = memory_semantic_key(merged)
    merged.fingerprint = memory_fingerprint(merged)
    existing_fingerprint = existing.fingerprint or memory_fingerprint(existing)
    if merged.fingerprint != existing_fingerprint:
        merged = merged.model_copy(
            update={
                "embedding_status": "pending",
                "embedding_model_id": None,
                "embedding_updated_at": None,
            }
        )
    return merged


def has_textual_overlap(left: str, right: str, *, minimum_overlap: int = 2) -> bool:
    left_tokens = set(memory_text_terms(left, min_latin_length=3))
    right_tokens = set(memory_text_terms(right, min_latin_length=3))
    if not left_tokens or not right_tokens:
        return False
    return len(left_tokens & right_tokens) >= minimum_overlap


def is_possible_memory_conflict(existing: MemoryRecord, incoming: MemoryWriteRequest) -> bool:
    if existing.kind != incoming.kind or existing.scope != incoming.scope:
        return False
    if existing.scope not in {MemoryScope.USER, MemoryScope.PROJECT}:
        return False
    return normalize_memory_text(existing.summary or existing.content) != normalize_memory_text(
        incoming.summary or incoming.content
    )


def should_replace_memory(
    existing: MemoryRecord,
    incoming: MemoryWriteRequest,
    *,
    textual_overlap: bool | None = None,
) -> bool:
    existing_text = existing.summary or existing.content
    incoming_text = incoming.summary or incoming.content
    existing_confidence = float(existing.confidence or 0.0)
    incoming_confidence = float(incoming.confidence or 0.0)
    if incoming.scope == MemoryScope.USER and incoming.kind == MemoryKind.USER_PREFERENCE:
        existing_topic = user_preference_topic(existing_text)
        if existing_topic and existing_topic == user_preference_topic(incoming_text):
            return True
    return (
        incoming.importance > existing.importance
        or incoming_confidence > existing_confidence
        or has_correction_signal(incoming_text)
        or (
            has_textual_overlap(existing_text, incoming_text)
            if textual_overlap is None
            else textual_overlap
        )
    )


def _semantic_anchor(record: MemoryWriteRequest | MemoryRecord) -> str:
    if record.kind == MemoryKind.USER_PREFERENCE:
        return f"user:{record.user_id or _namespace_anchor(record.namespace)}"
    if record.kind == MemoryKind.USER_PROFILE:
        return f"user-profile:{record.user_id or _namespace_anchor(record.namespace)}"
    if record.kind == MemoryKind.PROJECT_FACT:
        return f"project:{_namespace_anchor(record.namespace)}"
    if record.kind == MemoryKind.BRANCH_FINDING:
        root_thread_id = record.root_thread_id or _namespace_anchor(record.namespace)
        return f"branch-finding:{root_thread_id}:{record.source_branch_id or ''}"
    if record.root_thread_id:
        return f"thread:{record.root_thread_id}"
    return _namespace_anchor(record.namespace)


def _namespace_anchor(namespace: tuple[str, ...]) -> str:
    return "/".join(namespace[:4]) if namespace else "global"

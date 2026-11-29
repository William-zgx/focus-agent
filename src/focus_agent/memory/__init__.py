"""Structured memory models, retrieval, curation, and embedding services."""

from .assembler import build_memory_blocks, render_memory_block, sanitize_memory_text
from .curator import (
    MemoryCurator,
    MemoryCuratorDecision,
    MemoryPromotionCandidate,
    MemorySemanticConflict,
)
from .dedupe import (
    has_textual_overlap,
    memory_fingerprint,
    memory_resolution_key,
    memory_semantic_key,
    merge_duplicate_records,
    user_preference_topic,
)
from .embedding import (
    DeterministicTestEmbeddingProvider,
    MemoryEmbeddingError,
    OpenAICompatibleEmbeddingProvider,
    create_memory_embedding_provider,
)
from .embedding_policy import MemoryEmbeddingPolicy
from .embedding_service import MemoryEmbeddingService
from .extractor import MemoryExtractor
from .models import (
    MemoryAuditEvent,
    MemoryCandidate,
    MemoryExtractionResult,
    MemoryKind,
    MemoryRecord,
    MemoryRetrievalPlan,
    MemoryScope,
    MemorySearchHit,
    MemoryStatus,
    MemoryVisibility,
    MemoryWriteDecision,
    MemoryWriteDecisionStatus,
    MemoryWriteRequest,
    RetrievedMemoryBundle,
)
from .policy import MemoryPolicy
from .retriever import MemoryRetriever
from .scorer import score_memory_hit, score_memory_importance
from .service import MemoryService
from .writer import MemoryWriter

__all__ = [
    "MemoryExtractionResult",
    "MemoryExtractor",
    "DeterministicTestEmbeddingProvider",
    "MemoryEmbeddingError",
    "MemoryEmbeddingPolicy",
    "MemoryEmbeddingService",
    "OpenAICompatibleEmbeddingProvider",
    "create_memory_embedding_provider",
    "MemoryAuditEvent",
    "MemoryCandidate",
    "MemoryCurator",
    "MemoryCuratorDecision",
    "MemoryKind",
    "MemoryPolicy",
    "MemoryRecord",
    "MemoryRetrievalPlan",
    "MemoryRetriever",
    "MemoryScope",
    "MemorySearchHit",
    "MemoryService",
    "MemoryStatus",
    "MemoryVisibility",
    "MemoryWriteDecision",
    "MemoryWriteDecisionStatus",
    "MemoryWriteRequest",
    "MemoryWriter",
    "MemoryPromotionCandidate",
    "MemorySemanticConflict",
    "RetrievedMemoryBundle",
    "build_memory_blocks",
    "has_textual_overlap",
    "memory_fingerprint",
    "memory_resolution_key",
    "memory_semantic_key",
    "merge_duplicate_records",
    "render_memory_block",
    "sanitize_memory_text",
    "score_memory_hit",
    "score_memory_importance",
    "user_preference_topic",
]

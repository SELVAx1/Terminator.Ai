"""Deterministic lexical policy retrieval service over local platform markdown files.

Note: Uses `DeterministicHashEmbedder` (feature-hash lexical scoring) in memory over the
local markdown files under `knowledge_base/`. It does NOT query `0003_pgvector_rag.sql`
or produce neural/semantic embeddings at runtime.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from backend.schemas.domain import PlatformSlug
from knowledge_base.ingestion.ingest import (
    DeterministicHashEmbedder,
    EmbeddingProvider,
    ParsedPolicyDocument,
    PolicyChunk,
    build_policy_chunks,
    load_knowledge_base_documents,
)
from knowledge_base.ingestion.verify_freshness import DEFAULT_MAX_AGE_DAYS, is_document_stale


@dataclass(frozen=True)
class RetrievedPolicyEvidence:
    """Structured local policy retrieval output with provenance and staleness flags.

    Note: `similarity_score` reflects deterministic hash-vector lexical overlap plus an
    optional official-source boost, not neural semantic similarity. Policy evidence
    supports planning explanations ONLY and never grants authorization.
    """

    platform: str
    document_type: str
    title: str
    excerpt: str
    source_url: str
    is_official: bool
    jurisdiction: str
    effective_date: str | None
    last_verified_at: str
    document_version: str
    is_stale: bool
    similarity_score: float


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


class RAGPolicyService:
    """Retrieves relevant platform policy chunks with official-source preference and staleness checks."""

    def __init__(
        self,
        *,
        knowledge_base_dir: Path | None = None,
        embedder: EmbeddingProvider | None = None,
        max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    ) -> None:
        self._embedder = embedder or DeterministicHashEmbedder()
        self._max_age_days = max_age_days
        self._indexed: list[tuple[ParsedPolicyDocument, PolicyChunk]] = []
        for doc in load_knowledge_base_documents(knowledge_base_dir):
            for chunk in build_policy_chunks(doc, embedder=self._embedder):
                self._indexed.append((doc, chunk))

    def retrieve_platform_policy(
        self,
        *,
        platform: PlatformSlug,
        query: str,
        top_k: int = 3,
        prefer_official: bool = True,
        now: datetime | None = None,
    ) -> list[RetrievedPolicyEvidence]:
        """Retrieve top-k policy chunks for a platform with provenance metadata."""
        q_vec = self._embedder.embed(f"{platform.value} {query}")
        ref_now = now or datetime.now(UTC)

        scored: list[tuple[float, ParsedPolicyDocument, PolicyChunk]] = []
        for doc, chunk in self._indexed:
            if doc.platform != platform.value:
                continue
            sim = _cosine_similarity(q_vec, chunk.embedding)
            # Slight official-source ranking boost while retaining lexical hash-vector relevance
            rank_score = sim + (0.15 if (prefer_official and doc.is_official) else 0.0)
            scored.append((rank_score, doc, chunk))

        scored.sort(key=lambda item: item[0], reverse=True)
        results: list[RetrievedPolicyEvidence] = []
        for rank_score, doc, chunk in scored[:top_k]:
            results.append(
                RetrievedPolicyEvidence(
                    platform=doc.platform,
                    document_type=doc.document_type,
                    title=doc.title,
                    excerpt=chunk.chunk_text,
                    source_url=doc.source_url,
                    is_official=doc.is_official,
                    jurisdiction=doc.jurisdiction,
                    effective_date=doc.effective_date,
                    last_verified_at=doc.last_verified_at.isoformat(),
                    document_version=doc.document_version,
                    is_stale=is_document_stale(doc, max_age_days=self._max_age_days, now=ref_now),
                    similarity_score=round(min(1.0, max(0.0, rank_score)), 4),
                )
            )
        return results

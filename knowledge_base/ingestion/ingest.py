"""Knowledge base markdown parser, chunker, and deterministic lexical hash-vector embedder.

Note: This module does NOT perform runtime pgvector ingestion or neural semantic embedding.
"""

import hashlib
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import yaml

EMBEDDING_DIM = 1536
PRIORITY_PLATFORMS = ("twitter", "instagram", "facebook", "reddit")


class EmbeddingProvider(Protocol):
    """Pluggable text-to-vector embedding interface."""

    def embed(self, text: str) -> list[float]:
        ...


class DeterministicHashEmbedder:
    """Zero-network deterministic 1536-dim feature-hash lexical embedder for local policy lookup."""

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self._dim = dim

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self._dim
        tokens = re.findall(r"[a-z0-9_]+", (text or "").lower())
        if not tokens:
            return vec
        for tok in tokens:
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self._dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


@dataclass(frozen=True)
class ParsedPolicyDocument:
    platform: str
    document_type: str
    title: str
    source_url: str
    is_official: bool
    jurisdiction: str
    effective_date: str | None
    last_verified_at: datetime
    document_version: str
    content_hash: str
    body: str
    file_path: str


@dataclass(frozen=True)
class PolicyChunk:
    chunk_index: int
    chunk_text: str
    embedding: list[float]
    metadata: dict[str, Any]


def parse_policy_markdown(path: Path) -> ParsedPolicyDocument:
    """Parse YAML frontmatter and markdown body from a knowledge base file."""
    raw = path.read_text(encoding="utf-8")
    if not raw.startswith("---"):
        raise ValueError(f"Policy document {path} is missing YAML frontmatter.")

    parts = raw.split("---", 2)
    if len(parts) < 3:
        raise ValueError(f"Malformed frontmatter in {path}.")

    meta = yaml.safe_load(parts[1]) or {}
    body = parts[2].strip()
    verified_raw = str(meta.get("last_verified_at", datetime.now(UTC).isoformat()))
    verified_dt = datetime.fromisoformat(verified_raw)
    eff_raw = meta.get("effective_date")

    return ParsedPolicyDocument(
        platform=str(meta["platform"]).lower(),
        document_type=str(meta["document_type"]),
        title=str(meta["title"]),
        source_url=str(meta["source_url"]),
        is_official=bool(meta.get("is_official", True)),
        jurisdiction=str(meta.get("jurisdiction", "global")),
        effective_date=str(eff_raw) if eff_raw is not None else None,
        last_verified_at=verified_dt,
        document_version=str(meta.get("document_version", "1.0")),
        content_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        body=body,
        file_path=str(path),
    )


def chunk_markdown_text(text: str, max_chars: int = 700, overlap: int = 100) -> list[str]:
    """Split markdown into clean overlapping paragraph-aware chunks."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    current = ""

    for para in paragraphs:
        if len(current) + len(para) + 2 <= max_chars:
            current = f"{current}\n\n{para}".strip()
        else:
            if current:
                chunks.append(current)
                tail = current[-overlap:] if overlap > 0 else ""
                current = f"{tail}\n\n{para}".strip() if len(tail) + len(para) < max_chars else para
            else:
                chunks.append(para[:max_chars])
                current = para[max_chars - overlap :] if len(para) > max_chars else ""

    if current:
        chunks.append(current)
    return chunks


def load_knowledge_base_documents(base_dir: Path | None = None) -> list[ParsedPolicyDocument]:
    """Load policy documents ordered by platform priority (Twitter -> Instagram -> Facebook -> Reddit)."""
    root = base_dir or Path(__file__).resolve().parents[1]
    docs: list[ParsedPolicyDocument] = []
    for md_path in sorted(root.rglob("*.md")):
        if md_path.parent.name == "ingestion":
            continue
        docs.append(parse_policy_markdown(md_path))

    priority_rank = {slug: idx for idx, slug in enumerate(PRIORITY_PLATFORMS)}
    return sorted(
        docs,
        key=lambda d: (priority_rank.get(d.platform, 99), not d.is_official, d.title),
    )


def build_policy_chunks(
    doc: ParsedPolicyDocument,
    embedder: EmbeddingProvider | None = None,
) -> list[PolicyChunk]:
    """Chunk and embed a parsed policy document with full provenance metadata."""
    emb = embedder or DeterministicHashEmbedder()
    texts = chunk_markdown_text(doc.body)
    return [
        PolicyChunk(
            chunk_index=idx,
            chunk_text=chunk_text,
            embedding=emb.embed(f"{doc.platform} {doc.title} {chunk_text}"),
            metadata={
                "platform": doc.platform,
                "document_type": doc.document_type,
                "title": doc.title,
                "source_url": doc.source_url,
                "is_official": doc.is_official,
                "jurisdiction": doc.jurisdiction,
                "effective_date": doc.effective_date,
                "last_verified_at": doc.last_verified_at.isoformat(),
                "document_version": doc.document_version,
            },
        )
        for idx, chunk_text in enumerate(texts)
    ]

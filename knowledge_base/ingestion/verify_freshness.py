"""Freshness verification utility for RAG policy documents."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from knowledge_base.ingestion.ingest import ParsedPolicyDocument, load_knowledge_base_documents

DEFAULT_MAX_AGE_DAYS = 90


def is_document_stale(
    doc: ParsedPolicyDocument,
    *,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> bool:
    """Return True if last_verified_at is older than max_age_days."""
    ref = now or datetime.now(UTC)
    verified = doc.last_verified_at
    if verified.tzinfo is None:
        verified = verified.replace(tzinfo=UTC)
    return (ref - verified) > timedelta(days=max_age_days)


def audit_knowledge_base_freshness(
    base_dir: Path | None = None,
    *,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> list[dict[str, object]]:
    """Inspect all policy documents and report freshness status."""
    docs = load_knowledge_base_documents(base_dir)
    report: list[dict[str, object]] = []
    for doc in docs:
        report.append(
            {
                "platform": doc.platform,
                "title": doc.title,
                "is_official": doc.is_official,
                "document_version": doc.document_version,
                "last_verified_at": doc.last_verified_at.isoformat(),
                "is_stale": is_document_stale(doc, max_age_days=max_age_days, now=now),
                "source_url": doc.source_url,
            }
        )
    return report

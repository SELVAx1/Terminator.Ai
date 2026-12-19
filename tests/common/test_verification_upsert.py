"""Tests for Item 24: verification results upsert in place per footprint_id with attempts counter."""

from pathlib import Path
from uuid import uuid4

from backend.database.repositories import InMemoryRepository
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ContentType,
    LifecycleStatus,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
    VerificationOutcome,
)
from backend.services.report_service import build_campaign_report


def test_verifying_footprint_twice_upserts_and_reports_one_removal():
    repo = InMemoryRepository()
    user_id = uuid4()
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Verify Twice", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
    plat = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert plat is not None
    fp = repo.create_or_update_footprint(
        user_id=user_id,
        campaign_id=campaign.id,
        platform_id=plat.id,
        vault_id=None,
        external_item_id="ver-twice-1",
        content_type=ContentType.POST,
        source_url="https://x.com/owner/status/777",
        content_hash="h777",
        redacted_preview="Verified post",
        pii_categories=["public_content"],
        match_classification=MatchClassification.CONFIRMED_MATCH,
        confidence_score=0.98,
        removal_strategy=RemovalStrategy.SIMULATED,
        status=LifecycleStatus.VERIFIED,
    )

    first = repo.add_verification_result(
        user_id=user_id,
        footprint_id=fp.id,
        deletion_request_id=None,
        outcome=VerificationOutcome.CONFIRMED_REMOVED,
        check_method="dual_view",
        http_status=404,
        api_confirmed_absent=True,
        notes="first check",
    )
    second = repo.add_verification_result(
        user_id=user_id,
        footprint_id=fp.id,
        deletion_request_id=None,
        outcome=VerificationOutcome.CONFIRMED_REMOVED,
        check_method="dual_view",
        http_status=404,
        api_confirmed_absent=True,
        notes="second check",
    )

    rows = repo.list_verification_results(user_id, fp.id)
    assert len(rows) == 1
    assert rows[0].id == first.id
    assert second.attempts == 2
    assert second.last_verified_at is not None
    assert rows[0].notes == "second check"

    report = build_campaign_report(repo=repo, user_id=user_id, campaign_id=campaign.id)
    assert report is not None
    assert report["counts"]["confirmed_removed"] == 1


def test_migration_0013_adds_unique_index_and_attempts_counter():
    sql = Path("supabase/migrations/0013_verification_results_upsert.sql").read_text(encoding="utf-8")
    assert "uq_verification_results_footprint_id" in sql
    assert "attempts" in sql
    assert "last_verified_at" in sql

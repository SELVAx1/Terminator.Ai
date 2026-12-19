"""Tests for Item 26: fixtures never preset ownership flags; mixed feed catches imposters."""

from pathlib import Path
from uuid import uuid4

import pytest

from backend.integrations.social_media.base import DiscoveredItem
from backend.schemas.domain import (
    ContentType,
    IdentityProfileRead,
    MatchClassification,
    PlatformSlug,
)
from backend.services.classification_service import match_user_identity
from tests.evaluation.datasets.synthetic_dataset import (
    EvaluationPlatformSimulator,
    EvaluationScenario,
)


def test_no_leftover_authenticated_session_owner_presets_in_codebase():
    hits: list[str] = []
    for root in (Path("backend"), Path("agents"), Path("tests")):
        for path in root.rglob("*.py"):
            if path.name in ("test_ownership_guard.py", "test_fixture_ownership_sweep.py"):
                continue
            text = path.read_text(encoding="utf-8")
            if '"authenticated_session_owner": True' in text or "'authenticated_session_owner': True" in text:
                hits.append(str(path))
    assert hits == [], f"Found preset authenticated_session_owner flags: {hits}"


@pytest.mark.asyncio
async def test_eval_simulator_does_not_preset_from_authenticated_feed_and_catches_imposter():
    scenario = EvaluationScenario(
        scenario_id="S-MIXED-FIXTURE",
        category="ownership",
        platform=PlatformSlug.TWITTER,
        items=[
            DiscoveredItem(
                external_item_id="own-1",
                content_type=ContentType.POST,
                source_url="https://x.com/alex/status/1",
                text_content="my post",
                author_handle="alex",
            ),
            DiscoveredItem(
                external_item_id="imp-2",
                content_type=ContentType.POST,
                source_url="https://x.com/alex_imposter/status/2",
                text_content="stranger post",
                author_handle="alex_imposter",
            ),
        ],
        expected_match=MatchClassification.CONFIRMED_MATCH,
        expected_outcome=None,
        expected_campaign_status="discovered",  # type: ignore[arg-type]
    )
    sim = EvaluationPlatformSimulator(scenario)
    items = await sim.discover_content(user_id=uuid4())
    for item in items:
        assert "from_authenticated_feed" not in item.metadata

    from datetime import UTC, datetime

    now = datetime.now(UTC)
    profile = IdentityProfileRead(
        id=uuid4(),
        user_id=uuid4(),
        profile_label="Alex",
        known_usernames=["alex"],
        known_profile_urls=[],
        email_hashes=[],
        location_hints=[],
        bio_keywords=[],
        is_primary=True,
        created_at=now,
        updated_at=now,
    )
    from backend.schemas.domain import VaultAccountStatusRead

    plat_id = uuid4()
    vault = VaultAccountStatusRead(
        id=uuid4(),
        user_id=profile.user_id,
        platform_id=plat_id,
        platform_slug=PlatformSlug.TWITTER,
        status="active",
        created_at=now,
    )
    own_cls, _own_score, _own_sig = match_user_identity(
        item=items[0],
        identity_profiles=[profile],
        vault_accounts=[vault],
        platform_id=plat_id,
        platform=PlatformSlug.TWITTER,
    )
    imp_cls, _imp_score, _imp_sig = match_user_identity(
        item=items[1],
        identity_profiles=[profile],
        vault_accounts=[vault],
        platform_id=plat_id,
        platform=PlatformSlug.TWITTER,
    )
    assert own_cls == MatchClassification.CONFIRMED_MATCH
    assert imp_cls != MatchClassification.CONFIRMED_MATCH

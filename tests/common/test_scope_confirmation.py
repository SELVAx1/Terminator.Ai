"""Tests for Item 18: scope changes require confirmation; 'and <platform> too' uses last-mentioned state."""

from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.schemas.domain import AgentFramework, CampaignCreate, PlatformSlug
from backend.services.conversation_service import ConversationService
from backend.services.event_bus import CampaignEventBus
from backend.tools.gateway import ToolGateway


def _make_service(initial_platforms: list[PlatformSlug]):
    repo = InMemoryRepository()
    registry = SocialConnectorRegistry()
    for slug, pid in (
        (PlatformSlug.TWITTER, 1),
        (PlatformSlug.INSTAGRAM, 2),
        (PlatformSlug.FACEBOOK, 3),
        (PlatformSlug.REDDIT, 4),
    ):
        registry.register(SimulatedSocialConnector(slug, pid, simulated_items=[]))
    gateway = ToolGateway(repo=repo, connectors=registry)
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        token_encryption_key=Fernet.generate_key().decode("utf-8"),
    )
    svc = ConversationService(repo=repo, gateway=gateway, event_bus=CampaignEventBus(), settings=settings)
    user_id = uuid4()
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Scope Test", target_platforms=initial_platforms, is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
    return svc, repo, user_id, campaign


@pytest.mark.asyncio
async def test_mentioning_platform_in_passing_does_not_rewrite_scope():
    svc, repo, user_id, campaign = _make_service([PlatformSlug.INSTAGRAM])
    await svc.process_user_message(
        user_id=user_id,
        campaign_id=campaign.id,
        text="How does twitter deletion compare to reddit?",
    )
    updated = repo.get_campaign(user_id, campaign.id)
    assert updated is not None
    assert updated.target_platforms == ["instagram"]
    assert updated.summary_stats.get("last_mentioned_platform") in ("twitter", "reddit")


@pytest.mark.asyncio
async def test_and_twitter_too_proposes_switch_and_yes_applies_it():
    svc, repo, user_id, campaign = _make_service([PlatformSlug.INSTAGRAM])
    proposal = await svc.process_user_message(
        user_id=user_id,
        campaign_id=campaign.id,
        text="and twitter too",
    )
    # Scope must NOT mutate before confirmation
    before = repo.get_campaign(user_id, campaign.id)
    assert before is not None
    assert before.target_platforms == ["instagram"]
    assert before.summary_stats.get("pending_scope_platforms") == ["instagram", "twitter"]
    assert any(
        "switch to instagram + twitter?" in str(m.payload.get("prompt", "")).lower()
        for m in proposal
    )

    # One-word "yes" applies the stored proposal
    confirm = await svc.process_user_message(
        user_id=user_id,
        campaign_id=campaign.id,
        text="yes",
    )
    after = repo.get_campaign(user_id, campaign.id)
    assert after is not None
    assert after.target_platforms == ["instagram", "twitter"]
    assert "pending_scope_platforms" not in after.summary_stats
    assert any("instagram + twitter" in str(m.payload.get("prompt", "")).lower() for m in confirm)

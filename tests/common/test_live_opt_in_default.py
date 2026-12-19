"""Tests for Item 16: simulation off without live_platforms requires explicit opt-in & shows needs_setup."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.schemas.domain import AgentFramework, CampaignCreate, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import encode_persistent_profile_state
from backend.services.conversation_service import ConversationService
from backend.services.event_bus import CampaignEventBus
from backend.tools.gateway import ToolGateway


def test_no_live_platforms_key_arms_zero_live_platforms():
    repo = InMemoryRepository()
    fernet_key = Fernet.generate_key().decode("utf-8")
    enc = TokenEncryptor(fernet_key)
    user_id = uuid4()
    # Active vault session exists, simulation is OFF, but summary_stats has NO live_platforms key.
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state("sim://twitter")),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path="sim://twitter",
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Live No Opt-In", target_platforms=[PlatformSlug.TWITTER], is_simulation=False),
        AgentFramework.GOOGLE_ADK,
    )
    # Simulate legacy/missing key
    campaign.summary_stats.pop("live_platforms", None)

    registry = SocialConnectorRegistry()
    registry.register(SimulatedSocialConnector(PlatformSlug.TWITTER, 1, simulated_items=[]))
    gateway = ToolGateway(repo=repo, connectors=registry)

    decision = gateway.resolve_campaign_platform_mode(
        user_id=user_id,
        campaign=campaign,
        platform_slug=PlatformSlug.TWITTER,
    )
    assert decision.is_live is False
    assert decision.platform_opted_in is False
    assert "live_opt_in_missing" in decision.reason
    assert decision.needs_setup is True


@pytest.mark.asyncio
async def test_non_simulated_campaign_without_live_platforms_emits_needs_setup_not_discovery():
    repo = InMemoryRepository()
    fernet_key = Fernet.generate_key().decode("utf-8")
    enc = TokenEncryptor(fernet_key)
    user_id = uuid4()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state("sim://instagram")),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path="sim://instagram",
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Needs Setup", target_platforms=[PlatformSlug.INSTAGRAM], is_simulation=False),
        AgentFramework.GOOGLE_ADK,
    )
    campaign.summary_stats.pop("live_platforms", None)

    registry = SocialConnectorRegistry()
    registry.register(SimulatedSocialConnector(PlatformSlug.INSTAGRAM, 1, simulated_items=[]))
    gateway = ToolGateway(repo=repo, connectors=registry)
    settings = Settings(app_env="test", supabase_url="", supabase_service_role_key="", token_encryption_key=fernet_key)
    svc = ConversationService(repo=repo, gateway=gateway, event_bus=CampaignEventBus(), settings=settings)

    emitted = await svc.process_user_message(
        user_id=user_id,
        campaign_id=campaign.id,
        text="delete my instagram posts",
    )
    assert any(
        m.message_type.value == "progress_update" and m.payload.get("status") == "needs_setup"
        for m in emitted
    )
    assert not any(m.message_type.value == "discovered_item_card" for m in emitted)


def test_migration_0012_backfills_live_platforms_for_non_simulated_campaigns():
    sql = Path("supabase/migrations/0012_backfill_campaign_live_platforms.sql").read_text(encoding="utf-8")
    assert "live_platforms" in sql
    assert "is_simulation = false" in sql.lower()

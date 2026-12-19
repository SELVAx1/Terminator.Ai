"""Phase 7 tests for Google ADK 6-agent orchestration and ToolGateway integration."""

from uuid import uuid4

from cryptography.fernet import Fernet

from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ContentType,
    IdentityProfileCreate,
    LifecycleStatus,
    PlatformSlug,
)
from backend.security.encryption import TokenEncryptor
from backend.services.agent_runner_factory import get_agent_runner
from backend.tools.gateway import ToolGateway


async def test_google_adk_runner_executes_six_agents_and_verifies_removal():
    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    user_id = uuid4()
    sim_items = [
        DiscoveredItem(
            external_item_id="sim-tweet-1",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/sim-tweet-1",
            text_content="Contact me at alex@example.com",
            author_handle="alex",
            author_id="sim-user-1",
        )
    ]
    registry = SocialConnectorRegistry()
    registry.register(
        SimulatedSocialConnector(
            PlatformSlug.TWITTER,
            1,
            simulated_items=sim_items,
            authenticated_handle="alex",
        )
    )
    gateway = ToolGateway(repo=repo, connectors=registry)

    repo.create_identity_profile(
        user_id,
        IdentityProfileCreate(
            profile_label="Primary",
            full_name="Alex Rivera",
            known_usernames=["alex"],
            emails=["alex@example.com"],
        ),
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=enc.encrypt('{"cookies": [], "origins": []}'),
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="ADK E2E", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )

    runner = get_agent_runner(Settings(agent_framework="google_adk"), repo=repo, gateway=gateway)
    res1 = await runner.run(str(user_id), str(campaign.id), "Run discovery and planning")
    assert res1.framework == AgentFramework.GOOGLE_ADK
    assert res1.status == LifecycleStatus.NEEDS_USER_ACTION

    fps = repo.list_footprints(user_id, campaign_id=campaign.id)
    assert len(fps) == 1
    from datetime import UTC, datetime, timedelta

    fp_ids = [fps[0].id]
    card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=f"adk-{uuid4().hex}",
        footprint_ids=fp_ids,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type=ConsentActionType.CONTENT_REMOVAL.value,
    )
    repo.consume_approval_and_grant_consent(
        user_id=user_id,
        campaign_id=campaign.id,
        action_type=ConsentActionType.CONTENT_REMOVAL,
        requested_footprint_ids=fp_ids,
        approval_card_id=card_id,
    )
    res2 = await runner.run(str(user_id), str(campaign.id), "Execute authorized removal")
    assert res2.status == LifecycleStatus.VERIFIED
    assert res2.metadata["report"]["confirmed_removals"] == 1

    tasks = repo.list_agent_tasks(user_id, campaign.id)
    agent_names = {t["agent_name"] for t in tasks}
    assert agent_names == {
        "orchestrator",
        "discovery",
        "classification",
        "privacy_planning",
        "deletion_execution",
        "verification",
    }

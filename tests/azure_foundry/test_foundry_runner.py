"""Phase 8 tests for Azure AI Foundry 6-agent orchestration and parity with Google ADK."""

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


async def _run_scenario(framework_name: str):
    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    user_id = uuid4()
    sim_items = [
        DiscoveredItem(
            external_item_id="sim-tweet-42",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/sim-tweet-42",
            text_content="Old address 450 Market St., San Francisco",
            author_handle="alex",
            author_id="sim-user-42",
        ),
        DiscoveredItem(
            external_item_id="sim-other-99",
            content_type=ContentType.PROFILE,
            source_url="https://x.com/other_person",
            text_content="Chef in Boston",
            author_handle="other_person",
            author_id="sim-user-99",
            metadata={"author_name": "Jordan Smith"},
        ),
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
            location_hints=["San Francisco"],
        ),
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=enc.encrypt('{"cookies": [], "origins": []}'),
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Parity Check", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework(framework_name),
    )

    runner = get_agent_runner(Settings(agent_framework=framework_name), repo=repo, gateway=gateway)
    await runner.run(str(user_id), str(campaign.id), "Initial discovery")

    fps = repo.list_footprints(user_id, campaign_id=campaign.id)
    from datetime import UTC, datetime, timedelta

    fp_ids = [f.id for f in fps]
    card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=f"foundry-{uuid4().hex}",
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
    result = await runner.run(str(user_id), str(campaign.id), "Execute and verify")
    tasks = repo.list_agent_tasks(user_id, campaign.id)
    return result, tasks


async def test_azure_foundry_runner_and_parity_with_google_adk():
    adk_result, adk_tasks = await _run_scenario("google_adk")
    foundry_result, foundry_tasks = await _run_scenario("azure_foundry")

    assert foundry_result.framework == AgentFramework.AZURE_FOUNDRY
    assert foundry_result.status == LifecycleStatus.VERIFIED
    assert adk_result.status == foundry_result.status

    adk_rep = adk_result.metadata["report"]
    foundry_rep = foundry_result.metadata["report"]
    assert adk_rep["total_discovered"] == foundry_rep["total_discovered"] == 1
    assert adk_rep["confirmed_matches"] == foundry_rep["confirmed_matches"] == 1
    assert adk_rep["confirmed_removals"] == foundry_rep["confirmed_removals"] == 1
    assert {t["agent_name"] for t in foundry_tasks} == {t["agent_name"] for t in adk_tasks}

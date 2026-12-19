"""Tests for Item 17: structured intent routing with helpful how-to offer and clarify fallback."""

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


def _make_service():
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
        CampaignCreate(title="Intent Test", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
    return svc, repo, user_id, campaign


@pytest.mark.asyncio
async def test_how_do_i_clean_up_my_insta_answers_and_offers_to_run():
    svc, _repo, user_id, campaign = _make_service()
    emitted = await svc.process_user_message(
        user_id=user_id,
        campaign_id=campaign.id,
        text="how do I clean up my insta",
    )
    types = [m.message_type.value for m in emitted]
    assert types == ["user_answer", "agent_question"]
    prompt = emitted[1].payload["prompt"].lower()
    assert "instagram" in prompt
    assert "want me to" in prompt
    assert any("instagram" in qr.lower() for qr in emitted[1].payload.get("quick_replies", []))


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["clean", "run", "delete", "scan"])
async def test_bare_action_word_without_platform_asks_clarifying_question(text: str):
    svc, _repo, user_id, campaign = _make_service()
    emitted = await svc.process_user_message(
        user_id=user_id,
        campaign_id=campaign.id,
        text=text,
    )
    types = [m.message_type.value for m in emitted]
    assert types == ["user_answer", "agent_question"]
    assert "discovered_item_card" not in types
    assert "secure_entry_link" not in types


@pytest.mark.asyncio
async def test_platform_only_without_action_asks_clarifying_question():
    svc, _repo, user_id, campaign = _make_service()
    emitted = await svc.process_user_message(
        user_id=user_id,
        campaign_id=campaign.id,
        text="instagram",
    )
    types = [m.message_type.value for m in emitted]
    assert types == ["user_answer", "agent_question"]
    assert "discovered_item_card" not in types
    assert "secure_entry_link" not in types

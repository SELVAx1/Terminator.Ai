"""Tests for Item 14: block ladder resets after a clean post-cooldown run from every completion path."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from agents.shared.orchestration.pipeline import SharedAgentToolSet
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import TWITTER_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ContentType,
    LifecycleStatus,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider, encode_persistent_profile_state
from backend.tools.gateway import ToolGateway


class _CleanDeleteFakePage:
    def __init__(self) -> None:
        self.url = TWITTER_SELECTORS.home_url
        self.selectors = {TWITTER_SELECTORS.authenticated_indicator}
        self.context_cookies = [
            {
                "name": "auth_token",
                "value": "tok_ok",
                "domain": ".x.com",
                "path": "/",
                "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
            }
        ]

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        _ = selector
        return "owner"

    async def get_context_cookies(self) -> list[dict]:
        return list(self.context_cookies)

    async def goto(self, url: str) -> None:
        self.url = url
        self.selectors = {
            TWITTER_SELECTORS.authenticated_indicator,
            TWITTER_SELECTORS.feed_item_selector,
            TWITTER_SELECTORS.menu_button,
        }

    async def has_selector(self, selector: str) -> bool:
        return selector in self.selectors

    async def click(self, selector: str) -> None:
        if selector == TWITTER_SELECTORS.menu_button:
            self.selectors.add(TWITTER_SELECTORS.delete_menu_item)
        elif selector == TWITTER_SELECTORS.delete_menu_item:
            self.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
        elif selector == TWITTER_SELECTORS.confirm_delete_button:
            self.selectors.add(TWITTER_SELECTORS.deletion_confirmed_indicator)

    async def wait_for_selector(self, selector: str) -> bool:
        return selector in self.selectors

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        _ = max_items
        return []

    async def close(self) -> None:
        return None


async def _noop_pause(_s: float) -> None:
    return None


@pytest.mark.asyncio
async def test_pipeline_clean_run_after_7d_block_resets_consecutive_blocks(tmp_path: Path):
    fernet_key = Fernet.generate_key().decode("utf-8")
    enc = TokenEncryptor(fernet_key)
    repo = InMemoryRepository()
    user_id = uuid4()
    platform = PlatformSlug.TWITTER

    page = _CleanDeleteFakePage()
    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=lambda _d: page)
    cred_provider = CredentialProvider(repo=repo, encryptor=enc)
    conn = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=cred_provider,
        session_manager=mgr,
        pause_func=_noop_pause,
    )
    registry = SocialConnectorRegistry()
    registry.register(conn)

    profile_dir = mgr.persistent_profile_path(user_id, platform, create=True)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state(str(profile_dir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(profile_dir),
    )

    # Escalate to 3 consecutive blocks (7-day ladder) whose cooldown has now elapsed
    past = datetime.now(UTC) - timedelta(days=10)
    mgr.mark_blocked(user_id, platform, reason="b1", now=past)
    mgr.mark_blocked(user_id, platform, reason="b2", now=past)
    blocked = mgr.mark_blocked(user_id, platform, reason="b3", now=past)
    assert blocked.consecutive_blocks == 3
    assert blocked.cooldown_until is not None
    assert blocked.cooldown_until < datetime.now(UTC)

    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Post-cooldown", target_platforms=[platform], is_simulation=False),
        AgentFramework.GOOGLE_ADK,
    )
    plat = repo.get_platform_by_slug(platform)
    assert plat is not None
    fp = repo.create_or_update_footprint(
        user_id=user_id,
        campaign_id=campaign.id,
        platform_id=plat.id,
        vault_id=None,
        external_item_id="post-clean-1",
        content_type=ContentType.POST,
        source_url="https://x.com/owner/status/555",
        content_hash="h555",
        redacted_preview="Clean post",
        pii_categories=["public_content"],
        match_classification=MatchClassification.CONFIRMED_MATCH,
        confidence_score=0.98,
        removal_strategy=RemovalStrategy.BROWSER_SESSION,
        status=LifecycleStatus.PLANNED,
    )
    repo.add_footprint_evidence(
        user_id=user_id,
        footprint_id=fp.id,
        evidence_type="identity_signal",
        evidence_payload={"signals": ["authenticated_handle_match"], "confidence_score": 0.98},
        sha256_digest="sig-555",
    )
    token = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token="tok-item14",
        footprint_ids=[fp.id],
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="content_removal",
    )
    consent = repo.consume_approval_and_grant_consent(
        user_id=user_id,
        campaign_id=campaign.id,
        action_type=ConsentActionType.CONTENT_REMOVAL,
        requested_footprint_ids=[fp.id],
        approval_card_id=token,
    )
    assert consent is not None

    gateway = ToolGateway(repo=repo, connectors=registry)
    toolset = SharedAgentToolSet(repo=repo, gateway=gateway)

    executed, stage = await toolset.run_execution_stage(
        user_id=user_id,
        campaign_id=campaign.id,
        planned=[(fp, platform)],
    )
    assert len(executed) == 1
    assert stage.error_message is None

    sess = repo.get_browser_session(user_id, platform)
    assert sess is not None
    assert sess.consecutive_blocks == 0
    assert sess.session_status == "active"
    assert sess.cooldown_until is None
    assert sess.block_type is None
    assert sess.detected_at is None

    # Next block starts back at 24h (consecutive_blocks=1), NOT stuck at 7 days
    now = datetime.now(UTC)
    next_block = mgr.mark_blocked(user_id, platform, reason="new_block", now=now)
    assert next_block.consecutive_blocks == 1
    assert next_block.cooldown_until == now + timedelta(hours=24)


def test_mark_clean_run_completed_preserves_persistent_profile_path(tmp_path: Path):
    repo = InMemoryRepository()
    mgr = SessionManager(repo=repo, profile_root=tmp_path)
    user_id = uuid4()
    platform = PlatformSlug.INSTAGRAM
    pdir = mgr.persistent_profile_path(user_id, platform, create=True)

    mgr.mark_active(user_id, platform, profile_dir_name=str(pdir))
    mgr.mark_clean_run_completed(user_id, platform)

    sess = repo.get_browser_session(user_id, platform)
    assert sess is not None
    assert sess.profile_dir_name == str(pdir)
    assert sess.profile_dir_name != mgr.profile_dir_name(user_id, platform)

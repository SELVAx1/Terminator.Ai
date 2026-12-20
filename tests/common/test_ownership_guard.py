"""Tests for Item 1: exact handle ownership matching, risk separation, caching, and action guard."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import (
    FACEBOOK_SELECTORS,
    TWITTER_SELECTORS,
)
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ConsentGrantRequest,
    ConsentRead,
    ContentType,
    FootprintRead,
    LifecycleStatus,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
    VaultAccountStatusRead,
)
from backend.security.consent_guard import (
    ConsentViolationError,
    validate_content_removal_authorization,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from backend.services.classification_service import (
    match_user_identity,
)
from backend.tools.gateway import ToolGateway


class _FakeAuthPage:
    def __init__(
        self,
        *,
        handle: str | None,
        items: list[DiscoveredItem],
        selectors: set[str],
        cookies: list[dict],
    ) -> None:
        self.url = "https://x.com/home"
        self._handle = handle
        self._items = items
        self._selectors = selectors
        self._cookies = cookies
        self.handle_calls = 0

    async def refresh_url(self) -> str:
        return self.url

    async def goto(self, url: str) -> None:
        self.url = url

    async def has_selector(self, selector: str) -> bool:
        return selector in self._selectors

    async def get_context_cookies(self) -> list[dict]:
        return list(self._cookies)

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        _ = selector
        self.handle_calls += 1
        return self._handle

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        return list(self._items[:max_items])

    async def close(self) -> None:
        return None


def _setup_connected_browser_connector(
    tmp_path: Path,
    *,
    selectors,
    handle: str | None,
    items: list[DiscoveredItem],
    cookie_name: str,
    cookie_domain: str,
):
    from cryptography.fernet import Fernet

    repo = InMemoryRepository()
    user_id = uuid4()
    encryptor = TokenEncryptor(Fernet.generate_key().decode())
    profile_dir = tmp_path / "persistent" / user_id.hex / selectors.platform_slug.value
    profile_dir.mkdir(parents=True, exist_ok=True)
    enc = encryptor.encrypt(
        json.dumps({"mode": "persistent_profile", "profile_path": str(profile_dir)})
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=selectors.platform_slug,
        encrypted_session_state=enc,
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(profile_dir),
        last_verified_at=datetime.now(UTC),
        expiry_source="cookie",
    )
    fake_page = _FakeAuthPage(
        handle=handle,
        items=items,
        selectors={selectors.authenticated_indicator},
        cookies=[
            {
                "name": cookie_name,
                "value": "valid_session_val",
                "domain": cookie_domain,
                "path": "/",
                "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
            }
        ],
    )
    sessions = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        page_factory=lambda _p: fake_page,
    )
    connector = BrowserSessionConnector(
        selectors=selectors,
        credential_provider=CredentialProvider(repo=repo, encryptor=encryptor),
        session_manager=sessions,
    )
    return repo, user_id, connector, fake_page


def _make_footprint(user_id, campaign_id, platform_id, match_cls: MatchClassification) -> FootprintRead:
    now = datetime.now(UTC)
    return FootprintRead(
        id=uuid4(),
        user_id=user_id,
        campaign_id=campaign_id,
        platform_id=platform_id,
        external_item_id="ext-1",
        content_type=ContentType.POST,
        source_url="https://x.com/owner/status/1",
        redacted_preview="hello",
        pii_categories=[],
        match_classification=match_cls,
        confidence_score=0.98,
        removal_strategy=RemovalStrategy.BROWSER_SESSION,
        status=LifecycleStatus.PLANNED,
        discovered_at=now,
        updated_at=now,
    )


def test_canonicalize_handle_per_platform():
    from backend.services.classification_service import canonicalize_handle

    assert canonicalize_handle("@Alice_Dev/", PlatformSlug.TWITTER) == "alice_dev"
    assert canonicalize_handle("https://x.com/Alice_Dev/", PlatformSlug.TWITTER) == "alice_dev"
    assert canonicalize_handle("https://www.instagram.com/Alice_Dev/", PlatformSlug.INSTAGRAM) == "alice_dev"
    assert canonicalize_handle("u/Alice_Dev/", PlatformSlug.REDDIT) == "alice_dev"
    assert canonicalize_handle("https://www.reddit.com/user/Alice_Dev/", PlatformSlug.REDDIT) == "alice_dev"
    assert canonicalize_handle("https://www.reddit.com/u/Alice_Dev/", PlatformSlug.REDDIT) == "alice_dev"
    assert canonicalize_handle("https://www.facebook.com/Alice.Dev/", PlatformSlug.FACEBOOK) == "alice.dev"
    assert (
        canonicalize_handle("https://www.facebook.com/profile.php?id=100012345", PlatformSlug.FACEBOOK)
        == "id=100012345"
    )
    assert canonicalize_handle("https://www.instagram.com/p/ABC123/", PlatformSlug.INSTAGRAM) is None
    assert canonicalize_handle("https://x.com/home", PlatformSlug.TWITTER) is None
    assert canonicalize_handle("   ", PlatformSlug.TWITTER) is None
    assert canonicalize_handle(None, PlatformSlug.TWITTER) is None


@pytest.mark.asyncio
async def test_mixed_feed_only_confirms_exact_author_handle_match(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    mixed_items = [
        DiscoveredItem(
            external_item_id="own-1",
            content_type=ContentType.POST,
            source_url="https://x.com/My_Handle/status/101",
            text_content="My own post",
            author_handle="@My_Handle/",
        ),
        DiscoveredItem(
            external_item_id="stranger-1",
            content_type=ContentType.POST,
            source_url="https://x.com/stranger_acct/status/202",
            text_content="A stranger's retweeted post",
            author_handle="stranger_acct",
        ),
        DiscoveredItem(
            external_item_id="unknown-1",
            content_type=ContentType.POST,
            source_url="https://x.com/i/status/303",
            text_content="Post with missing author handle",
            author_handle=None,
        ),
    ]
    repo, user_id, connector, _ = _setup_connected_browser_connector(
        tmp_path,
        selectors=TWITTER_SELECTORS,
        handle="https://x.com/my_handle/",
        items=mixed_items,
        cookie_name="auth_token",
        cookie_domain=".x.com",
    )
    platform = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert platform is not None
    vault_statuses = repo.list_vault_statuses(user_id)

    with caplog.at_level(logging.WARNING):
        discovered = await connector.discover_content(user_id=user_id, max_items=10)
    # Item 3: discovery scopes strictly to the authenticated handle and discards non-matching items.
    assert [i.external_item_id for i in discovered] == ["own-1"]
    assert discovered[0].metadata["owner_handle"] == "my_handle"
    assert "authenticated_session_owner" not in discovered[0].metadata
    assert "stranger_acct" in caplog.text
    assert "unknown" in caplog.text

    cls_own, score_own, sig_own = match_user_identity(
        item=discovered[0],
        identity_profiles=[],
        vault_accounts=vault_statuses,
        platform_id=platform.id,
        platform=PlatformSlug.TWITTER,
    )
    assert cls_own == MatchClassification.CONFIRMED_MATCH
    assert score_own == 0.98
    assert "authenticated_handle_match" in sig_own

    # Direct classification-layer defense-in-depth check still scores mismatch vs missing distinctly.
    stranger_tagged = mixed_items[1].model_copy(
        update={
            "metadata": {
                "from_authenticated_feed": True,
                "authenticated_session_handle": "my_handle",
            }
        }
    )
    unknown_tagged = mixed_items[2].model_copy(
        update={
            "metadata": {
                "from_authenticated_feed": True,
                "authenticated_session_handle": "my_handle",
            }
        }
    )

    cls_str, score_str, sig_str = match_user_identity(
        item=stranger_tagged,
        identity_profiles=[],
        vault_accounts=vault_statuses,
        platform_id=platform.id,
        platform=PlatformSlug.TWITTER,
    )
    assert cls_str == MatchClassification.REQUIRES_USER_REVIEW
    assert 0.10 <= score_str <= 0.15
    assert "author_handle_mismatch" in sig_str

    cls_unk, score_unk, sig_unk = match_user_identity(
        item=unknown_tagged,
        identity_profiles=[],
        vault_accounts=vault_statuses,
        platform_id=platform.id,
        platform=PlatformSlug.TWITTER,
    )
    assert cls_unk == MatchClassification.REQUIRES_USER_REVIEW
    assert 0.35 <= score_unk <= 0.45
    assert "author_handle_missing" in sig_unk
    assert sig_unk != sig_str


@pytest.mark.asyncio
async def test_unreadable_authenticated_handle_routes_all_to_review_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    items = [
        DiscoveredItem(
            external_item_id="fb-1",
            content_type=ContentType.POST,
            source_url="https://www.facebook.com/someone/posts/111",
            text_content="Some Facebook post",
            author_handle="someone",
        ),
    ]
    repo, user_id, connector, fake_page = _setup_connected_browser_connector(
        tmp_path,
        selectors=FACEBOOK_SELECTORS,
        handle=None,
        items=items,
        cookie_name="c_user",
        cookie_domain=".facebook.com",
    )
    fake_page._cookies.append(
        {
            "name": "xs",
            "value": "valid_xs_val",
            "domain": ".facebook.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    )
    platform = repo.get_platform_by_slug(PlatformSlug.FACEBOOK)
    assert platform is not None
    vault_statuses = repo.list_vault_statuses(user_id)

    from backend.integrations.social_media.browser.connector import BrowserChallengeError

    with caplog.at_level(logging.WARNING), pytest.raises(BrowserChallengeError) as exc_info:
        await connector.discover_content(user_id=user_id, max_items=10)

    assert "handle" in str(exc_info.value).lower()
    assert "facebook" in caplog.text.lower()

    # Defense-in-depth: classification layer still routes items with missing session handle to review.
    unscoped_item = items[0].model_copy(
        update={"metadata": {"from_authenticated_feed": True, "authenticated_session_handle": None}}
    )
    cls, score, signals = match_user_identity(
        item=unscoped_item,
        identity_profiles=[],
        vault_accounts=vault_statuses,
        platform_id=platform.id,
        platform=PlatformSlug.FACEBOOK,
    )
    assert cls == MatchClassification.REQUIRES_USER_REVIEW
    assert 0.35 <= score <= 0.45
    assert "authenticated_handle_missing" in signals


@pytest.mark.asyncio
async def test_authenticated_handle_cached_once_per_session(tmp_path: Path):
    items = [
        DiscoveredItem(
            external_item_id=f"own-{i}",
            content_type=ContentType.POST,
            source_url=f"https://x.com/my_handle/status/{i}",
            text_content=f"Post {i}",
            author_handle="my_handle",
        )
        for i in range(5)
    ]
    _, user_id, connector, fake_page = _setup_connected_browser_connector(
        tmp_path,
        selectors=TWITTER_SELECTORS,
        handle="my_handle",
        items=items,
        cookie_name="auth_token",
        cookie_domain=".x.com",
    )

    await connector.discover_content(user_id=user_id, max_items=10)
    await connector.discover_content(user_id=user_id, max_items=10)
    assert fake_page.handle_calls == 1


def test_bare_authenticated_session_owner_flag_never_confirms_match():
    platform_id = uuid4()
    vault = [
        VaultAccountStatusRead(
            id=uuid4(),
            user_id=uuid4(),
            platform_id=platform_id,
            platform_slug=PlatformSlug.TWITTER,
            account_label="owner",
            status="active",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    ]
    item = DiscoveredItem(
        external_item_id="x-bare-flag",
        content_type=ContentType.POST,
        source_url="https://x.com/stranger/status/999",
        text_content="Stranger post with forged bare flag",
        author_handle="stranger",
        metadata={"authenticated_session_owner": True},
    )
    cls, score, signals = match_user_identity(
        item=item,
        identity_profiles=[],
        vault_accounts=vault,
        platform_id=platform_id,
        platform=PlatformSlug.TWITTER,
    )
    assert cls != MatchClassification.CONFIRMED_MATCH
    assert "authenticated_browser_session_owner" not in signals
    assert score < 0.90


def test_action_layer_guard_requires_confirmed_handle_match():
    user_id = uuid4()
    campaign_id = uuid4()
    platform_id = uuid4()
    fp_confirmed = _make_footprint(user_id, campaign_id, platform_id, MatchClassification.CONFIRMED_MATCH)
    card_id = uuid4()
    consent = ConsentRead(
        id=uuid4(),
        user_id=user_id,
        campaign_id=campaign_id,
        approval_card_id=card_id,
        action_type=ConsentActionType.CONTENT_REMOVAL,
        target_scope={
            "footprint_ids": [str(fp_confirmed.id)],
            "user_verified_footprint_ids": [str(fp_confirmed.id)],
        },
        consent_text_version="v1",
        confirmation_phrase_verified=False,
        granted_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    tok = {
        "id": card_id,
        "user_id": user_id,
        "campaign_id": campaign_id,
        "action_type": ConsentActionType.CONTENT_REMOVAL.value,
        "footprint_ids": {str(fp_confirmed.id)},
        "consumed_at": datetime.now(UTC),
    }

    with pytest.raises(ConsentViolationError):
        validate_content_removal_authorization(
            user_id=user_id,
            campaign_id=campaign_id,
            footprint=fp_confirmed,
            consent=consent,
            identity_signals=[],
            approval_token=tok,
        )

    with pytest.raises(ConsentViolationError):
        validate_content_removal_authorization(
            user_id=user_id,
            campaign_id=campaign_id,
            footprint=fp_confirmed,
            consent=consent,
            identity_signals=["email_hash_match", "username_match"],
            approval_token=tok,
        )

    fp_review = _make_footprint(user_id, campaign_id, platform_id, MatchClassification.REQUIRES_USER_REVIEW)
    consent_review = consent.model_copy(
        update={
            "target_scope": {
                "footprint_ids": [str(fp_review.id)],
                "user_verified_footprint_ids": [str(fp_review.id)],
            }
        }
    )
    tok_review = {**tok, "footprint_ids": {str(fp_review.id)}}
    with pytest.raises(ConsentViolationError):
        validate_content_removal_authorization(
            user_id=user_id,
            campaign_id=campaign_id,
            footprint=fp_review,
            consent=consent_review,
            identity_signals=["authenticated_handle_match"],
            approval_token=tok_review,
        )

    validate_content_removal_authorization(
        user_id=user_id,
        campaign_id=campaign_id,
        footprint=fp_confirmed,
        consent=consent,
        identity_signals=["authenticated_handle_match"],
        approval_token=tok,
    )


@pytest.mark.asyncio
async def test_gateway_execute_refuses_without_handle_match_evidence():
    repo = InMemoryRepository()
    user_id = uuid4()
    platform = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert platform is not None
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="Guard Test",
            target_platforms=[PlatformSlug.TWITTER],
            is_simulation=True,
        ),
        AgentFramework.GOOGLE_ADK,
    )
    fp = repo.create_or_update_footprint(
        user_id=user_id,
        campaign_id=campaign.id,
        platform_id=platform.id,
        vault_id=None,
        external_item_id="tw-no-handle-ev",
        content_type=ContentType.POST,
        source_url="https://x.com/stranger/status/555",
        content_hash="abc",
        redacted_preview="stranger post",
        pii_categories=["public_content"],
        match_classification=MatchClassification.CONFIRMED_MATCH,
        confidence_score=0.90,
        removal_strategy=RemovalStrategy.SIMULATED,
        status=LifecycleStatus.PLANNED,
    )
    repo.add_footprint_evidence(
        user_id=user_id,
        footprint_id=fp.id,
        evidence_type="identity_signal",
        evidence_payload={"signals": ["email_hash_match", "username_match"], "confidence_score": 0.90},
        sha256_digest="sig-digest",
    )
    consent = repo.grant_consent(
        user_id,
        ConsentGrantRequest(
            campaign_id=campaign.id,
            action_type=ConsentActionType.CONTENT_REMOVAL,
            footprint_ids=[fp.id],
        ),
    )
    gw = ToolGateway(repo=repo, connectors=SocialConnectorRegistry())
    with pytest.raises(ConsentViolationError):
        await gw.execute_supported_content_removal(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp.id,
            consent_id=consent.id,
            platform_slug=PlatformSlug.TWITTER,
        )

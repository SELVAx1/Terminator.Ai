"""Integration tests for BrowserSessionConnector (login, 3-step delete, challenges, dual-view verify)."""

import json
from uuid import UUID, uuid4

import httpx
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
    IdentityProfileCreate,
    LifecycleStatus,
    LoginOutcome,
    PlatformSlug,
    VerificationOutcome,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from backend.tools.gateway import ToolGateway


class MockBrowserPage:
    """In-memory browser page simulating DOM states, challenges, blocks, and 3-step deletion."""

    def __init__(self) -> None:
        self.url = "about:blank"
        self.logged_in = False
        self.selectors: set[str] = set()
        self.filled: list[tuple[str, str]] = []
        self.deleted_urls: set[str] = set()
        self.feed_items: list[DiscoveredItem] = []
        self.challenge_on_item_url: str | None = None
        self.block_on_item_url: str | None = None
        self.skip_confirm_dialog = False
        self.authenticated_handle: str | None = "alex"
        self.close_count: int = 0
        self.refuse_hydration: bool = False

    async def close(self) -> None:
        self.close_count += 1

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        _ = selector
        return self.authenticated_handle

    async def hydrate_session(self, cookies: list[dict], origins: list[dict]) -> None:
        _ = origins
        if cookies and not self.refuse_hydration:
            self.logged_in = True

    async def goto(self, url: str) -> None:
        self.url = url
        self.selectors.clear()
        if self.logged_in:
            self.selectors.add(TWITTER_SELECTORS.authenticated_indicator)
            if url == self.challenge_on_item_url:
                self.selectors.add('input[data-testid="ocfEnterTextTextInput"]')
            elif url == self.block_on_item_url:
                self.selectors.add('text="Action blocked"')
            elif url in self.deleted_urls and "/status/" in url:
                # Post was deleted: show tombstone indicator so verify_deletion can confirm removal.
                self.selectors.add(TWITTER_SELECTORS.deletion_confirmed_indicator)
            elif url not in self.deleted_urls and "/status/" in url:
                self.selectors.add(TWITTER_SELECTORS.feed_item_selector)
                self.selectors.add(TWITTER_SELECTORS.menu_button)
        else:
            self.selectors.add(TWITTER_SELECTORS.username_input)
            self.selectors.add(TWITTER_SELECTORS.password_input)
            self.selectors.add(TWITTER_SELECTORS.submit_button)

    async def has_selector(self, selector: str) -> bool:
        return selector in self.selectors

    async def fill_input(self, selector: str, value: str) -> None:
        self.filled.append((selector, value))

    async def click(self, selector: str) -> None:
        if selector == TWITTER_SELECTORS.submit_button:
            self.logged_in = True
            self.selectors.clear()
            self.selectors.add(TWITTER_SELECTORS.authenticated_indicator)
        elif selector == TWITTER_SELECTORS.menu_button:
            self.selectors.add(TWITTER_SELECTORS.delete_menu_item)
        elif selector == TWITTER_SELECTORS.delete_menu_item and not self.skip_confirm_dialog:
            self.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
        elif selector == TWITTER_SELECTORS.confirm_delete_button:
            self.deleted_urls.add(self.url)
            self.selectors.discard(TWITTER_SELECTORS.feed_item_selector)
            self.selectors.add(TWITTER_SELECTORS.deletion_confirmed_indicator)

    async def wait_for_selector(self, selector: str) -> bool:
        return selector in self.selectors

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        return self.feed_items[:max_items]

    async def observe_dom(self, **_kwargs) -> dict:
        if TWITTER_SELECTORS.confirm_delete_button in self.selectors:
            return {
                "url": self.url,
                "title": "Confirm delete",
                "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
                "elements": [
                    {
                        "role": "button",
                        "name": "Delete",
                        "clickable": True,
                        "in_dialog": True,
                        "selector": TWITTER_SELECTORS.confirm_delete_button,
                    }
                ],
            }
        if TWITTER_SELECTORS.delete_menu_item in self.selectors:
            if self.skip_confirm_dialog:
                return {
                    "url": self.url,
                    "title": "Post menu (no confirm)",
                    "dialog": None,
                    "elements": [],
                }
            return {
                "url": self.url,
                "title": "Post menu",
                "dialog": {"heading": "Options", "buttons": ["Delete"]},
                "elements": [
                    {
                        "role": "menuitem",
                        "name": "Delete",
                        "clickable": True,
                        "in_dialog": True,
                        "selector": TWITTER_SELECTORS.delete_menu_item,
                    }
                ],
            }
        if TWITTER_SELECTORS.menu_button in self.selectors:
            return {
                "url": self.url,
                "title": "Post",
                "dialog": None,
                "elements": [
                    {
                        "role": "button",
                        "name": "More options",
                        "clickable": True,
                        "selector": TWITTER_SELECTORS.menu_button,
                    }
                ],
            }
        return {"url": self.url, "title": "Empty", "dialog": None, "elements": []}

    async def click_observed(self, _index: int, element=None) -> None:
        if element is not None and element.selector:
            await self.click(element.selector)


async def _no_pause(_seconds: float) -> None:
    return None


async def test_cookie_reuse_skips_login_and_3step_delete_with_dual_verification():
    page = MockBrowserPage()
    page.logged_in = True  # Existing cookies already authenticate!
    page.feed_items = [
        DiscoveredItem(
            external_item_id="tw-1",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/tw-1",
            text_content="Contact alex@example.com",
            author_handle="alex",
        )
    ]

    def public_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in page.deleted_urls:
            return httpx.Response(404, text="Post unavailable")
        return httpx.Response(200, text="Public tweet")

    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    cred_provider = CredentialProvider(repo=repo, encryptor=encryptor)
    sess_mgr = SessionManager(repo=repo, page_factory=lambda _p: page)

    user_id = uuid4()
    valid_state = json.dumps(
        {
            "cookies": [
                {"name": "auth_token", "value": "tok_test", "domain": ".x.com"},
                {"name": "ct0", "value": "ct0_test", "domain": ".x.com"},
            ],
            "origins": [],
        }
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(valid_state),
    )

    async def _nav_model(prompt: str) -> str:
        if "More options" in prompt:
            return json.dumps({"action": "click", "index": 1, "reason": "Open post menu"})
        if 'Dialog: "Delete post?"' in prompt:
            return json.dumps({"action": "request_commit", "index": 1, "reason": "Confirm deletion"})
        if 'Dialog: "Options"' in prompt:
            # Skip intermediate destructive click via deterministic selector transition
            page.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
            return json.dumps({"action": "wait", "ms": 0, "reason": "Open confirmation dialog"})
        return json.dumps({"action": "stop", "reason": "No delete path found"})

    connector = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=cred_provider,
        session_manager=sess_mgr,
        public_transport=httpx.MockTransport(public_handler),
        pause_func=_no_pause,
        navigation_model_caller=_nav_model,
    )

    # Cookie check skips login entirely -> filled stays empty
    items = await connector.discover_content(user_id=user_id)
    assert len(items) == 1
    assert page.filled == []

    # Unconfirmed click fails rather than reporting deleted
    page.skip_confirm_dialog = True
    failed_del = await connector.delete_content(
        user_id=user_id, external_item_id="tw-1", source_url="https://x.com/alex/status/tw-1"
    )
    assert failed_del.success is False

    # Confirmed 3-step deletion succeeds, then dual-view verifies CONFIRMED_REMOVED
    page.skip_confirm_dialog = False
    ok_del = await connector.delete_content(
        user_id=user_id, external_item_id="tw-1", source_url="https://x.com/alex/status/tw-1"
    )
    assert ok_del.success is True
    verif = await connector.verify_item_removal(
        external_item_id="tw-1",
        source_url="https://x.com/alex/status/tw-1",
        user_id=user_id,
    )
    assert verif.outcome == VerificationOutcome.CONFIRMED_REMOVED

    # Expired/refused session cannot re-authenticate: browser check is bypassed and
    # verification falls back to the public HTTP probe, which returns 404 → PUBLICLY_INACCESSIBLE.
    page.logged_in = False
    page.refuse_hydration = True  # Simulate expired cookies: hydration is refused
    logged_out_verif = await connector.verify_item_removal(
        external_item_id="tw-1",
        source_url="https://x.com/alex/status/tw-1",
        user_id=user_id,
    )
    assert logged_out_verif.outcome == VerificationOutcome.PUBLICLY_INACCESSIBLE


async def test_mid_run_challenge_aborts_batch_to_partially_completed():
    page = MockBrowserPage()
    page.logged_in = True
    page.feed_items = [
        DiscoveredItem(
            external_item_id="tw-10",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/tw-10",
            text_content="First post",
            author_handle="alex",
        ),
        DiscoveredItem(
            external_item_id="tw-20",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/tw-20",
            text_content="Second post triggers OTP",
            author_handle="alex",
        ),
    ]
    page.challenge_on_item_url = "https://x.com/alex/status/tw-20"

    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    cred_provider = CredentialProvider(repo=repo, encryptor=encryptor)
    sess_mgr = SessionManager(repo=repo, page_factory=lambda _p: page)
    async def _challenge_nav_model(prompt: str) -> str:
        if "More options" in prompt:
            return json.dumps({"action": "click", "index": 1, "reason": "Open post menu"})
        if 'Dialog: "Delete post?"' in prompt:
            return json.dumps({"action": "request_commit", "index": 1, "reason": "Confirm deletion"})
        if 'Dialog: "Options"' in prompt:
            page.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
            return json.dumps({"action": "wait", "ms": 0, "reason": "Open confirmation dialog"})
        return json.dumps({"action": "stop", "reason": "No delete path found"})

    connector = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=cred_provider,
        session_manager=sess_mgr,
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
        pause_func=_no_pause,
        navigation_model_caller=_challenge_nav_model,
    )

    registry = SocialConnectorRegistry()
    registry.register(connector)
    gateway = ToolGateway(repo=repo, connectors=registry)

    user_id = uuid4()
    repo.create_identity_profile(
        user_id, IdentityProfileCreate(profile_label="Primary", known_usernames=["alex"])
    )
    valid_state = json.dumps(
        {
            "cookies": [
                {"name": "auth_token", "value": "tok_test", "domain": ".x.com"},
                {"name": "ct0", "value": "ct0_test", "domain": ".x.com"},
            ],
            "origins": [],
        }
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(valid_state),
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="Partial Abort Test",
            target_platforms=[PlatformSlug.TWITTER],
            is_simulation=False,
            live_platforms=[PlatformSlug.TWITTER],
        ),
        AgentFramework.GOOGLE_ADK,
    )

    toolset = SharedAgentToolSet(gateway=gateway, repo=repo)
    disc, _ = await toolset.run_discovery_stage(
        user_id=user_id,
        campaign_id=campaign.id,
        platforms=[PlatformSlug.TWITTER],
        usernames=[],
        profile_urls=[],
    )
    cls, _ = toolset.run_classification_stage(user_id=user_id, campaign_id=campaign.id, discovered=disc)
    planned, _ = toolset.run_planning_stage(user_id=user_id, campaign_id=campaign.id, classified=cls)

    from datetime import UTC, datetime, timedelta

    fp_ids = [UUID(d["footprint_id"]) for d in disc]
    card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=f"bsc-{uuid4().hex}",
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

    executed, st_exec = await toolset.run_execution_stage(
        user_id=user_id, campaign_id=campaign.id, planned=planned
    )
    assert st_exec.error_message == LifecycleStatus.NEEDS_USER_ACTION.value
    assert len(executed) == 2

    # Check session status immediately after execution, before verification re-authenticates the page.
    sess = repo.get_browser_session(user_id, PlatformSlug.TWITTER)
    assert sess is not None and sess.session_status == "needs_user"
    assert sess.challenge_reason == "otp"
    assert LoginOutcome.NEEDS_USER.value == "NEEDS_USER"

    verifs, _ = await toolset.run_verification_stage(
        user_id=user_id, campaign_id=campaign.id, executed=[executed[0]]
    )
    report = toolset.consolidate_report(
        user_id=user_id,
        campaign_id=campaign.id,
        framework=AgentFramework.GOOGLE_ADK,
        stage_results=[st_exec],
        verifications=verifs,
    )
    assert report.status == LifecycleStatus.PARTIALLY_COMPLETED


async def test_blocked_account_halts_and_reports_honestly():
    from backend.services.report_service import build_campaign_report

    page = MockBrowserPage()
    page.logged_in = True
    page.feed_items = [
        DiscoveredItem(
            external_item_id="tw-blk-1",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/tw-blk-1",
            text_content="Blocked item",
            author_handle="alex",
        ),
        DiscoveredItem(
            external_item_id="tw-blk-2",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/tw-blk-2",
            text_content="Never reached",
            author_handle="alex",
        ),
    ]
    page.block_on_item_url = "https://x.com/alex/status/tw-blk-1"

    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    cred_provider = CredentialProvider(repo=repo, encryptor=encryptor)
    sess_mgr = SessionManager(repo=repo, page_factory=lambda _p: page)
    connector = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=cred_provider,
        session_manager=sess_mgr,
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        pause_func=_no_pause,
    )
    registry = SocialConnectorRegistry()
    registry.register(connector)
    gateway = ToolGateway(repo=repo, connectors=registry)

    user_id = uuid4()
    repo.create_identity_profile(
        user_id, IdentityProfileCreate(profile_label="Primary", known_usernames=["alex"])
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(
            json.dumps(
                {
                    "cookies": [
                        {"name": "auth_token", "value": "tok", "domain": ".x.com"},
                        {"name": "ct0", "value": "ct0", "domain": ".x.com"},
                    ],
                    "origins": [],
                }
            )
        ),
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="Block Honesty Test",
            target_platforms=[PlatformSlug.TWITTER],
            is_simulation=False,
            live_platforms=[PlatformSlug.TWITTER],
        ),
        AgentFramework.GOOGLE_ADK,
    )
    toolset = SharedAgentToolSet(gateway=gateway, repo=repo)
    disc, _ = await toolset.run_discovery_stage(
        user_id=user_id,
        campaign_id=campaign.id,
        platforms=[PlatformSlug.TWITTER],
        usernames=[],
        profile_urls=[],
    )
    cls, _ = toolset.run_classification_stage(user_id=user_id, campaign_id=campaign.id, discovered=disc)
    planned, _ = toolset.run_planning_stage(user_id=user_id, campaign_id=campaign.id, classified=cls)
    from datetime import UTC, datetime, timedelta

    fp_ids = [UUID(d["footprint_id"]) for d in disc]
    card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=f"bsc-blk-{uuid4().hex}",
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
    executed, _ = await toolset.run_execution_stage(
        user_id=user_id, campaign_id=campaign.id, planned=planned
    )
    assert len(executed) == 1  # Halted on first block; second item untouched

    report = build_campaign_report(repo=repo, user_id=user_id, campaign_id=campaign.id)
    assert report is not None
    assert report["counts"]["confirmed_removed"] == 0
    assert report["counts"]["blocked_platforms"] == 1
    assert report["blocked_accounts"][0]["status"] == "BLOCKED"
    assert report["blocked_accounts"][0]["cooldown_until"] is not None
    assert "BLOCKED" in report["blocked_accounts"][0]["resume_note"]


def _make_connector_with_page(
    page: MockBrowserPage,
    nav_model=None,
) -> tuple[BrowserSessionConnector, "InMemoryRepository", UUID]:
    """Return (connector, repo, user_id) with pre-loaded Twitter vault cookies."""
    import json

    from cryptography.fernet import Fernet

    from backend.security.encryption import TokenEncryptor
    from backend.security.vault import CredentialProvider

    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    cred_provider = CredentialProvider(repo=repo, encryptor=encryptor)
    sess_mgr = SessionManager(repo=repo, page_factory=lambda _p: page)

    async def _default_model(prompt: str) -> str:
        return json.dumps({"action": "stop", "reason": "no op"})

    connector = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=cred_provider,
        session_manager=sess_mgr,
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        pause_func=_no_pause,
        navigation_model_caller=nav_model or _default_model,
    )

    user_id = uuid4()
    valid_state = json.dumps(
        {
            "cookies": [
                {"name": "auth_token", "value": "tok", "domain": ".x.com"},
                {"name": "ct0", "value": "ct0", "domain": ".x.com"},
            ],
            "origins": [],
        }
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(valid_state),
    )
    return connector, repo, user_id


async def test_page_closed_after_agent_stopped():
    """Agent returns stopped (no delete path) → page.close() called exactly once."""
    import json

    page = MockBrowserPage()
    page.logged_in = True

    async def _stop_model(prompt: str) -> str:
        return json.dumps({"action": "stop", "reason": "nothing to do"})

    connector, _repo, user_id = _make_connector_with_page(page, nav_model=_stop_model)
    result = await connector.delete_content(
        user_id=user_id,
        external_item_id="tw-stop",
        source_url="https://x.com/alex/status/tw-stop",
    )
    assert result.success is False
    assert page.close_count == 1


async def test_page_closed_after_step_limit():
    """Agent always scrolls → hits step_limit → page.close() called exactly once."""
    import json

    page = MockBrowserPage()
    page.logged_in = True
    page.selectors.add(TWITTER_SELECTORS.feed_item_selector)
    page.selectors.add(TWITTER_SELECTORS.menu_button)

    async def _scroll_model(prompt: str) -> str:
        return json.dumps({"action": "scroll", "direction": "down", "reason": "keep scrolling"})

    connector, _repo, user_id = _make_connector_with_page(page, nav_model=_scroll_model)
    result = await connector.delete_content(
        user_id=user_id,
        external_item_id="tw-scroll",
        source_url="https://x.com/alex/status/tw-scroll",
    )
    assert result.success is False
    assert result.error_code == "deletion_unverified"
    assert page.close_count == 1


async def test_page_closed_after_failed_verification():
    """Agent commits but verify sees post still present → page.close() called exactly once."""
    import json

    page = MockBrowserPage()
    page.logged_in = True

    async def _commit_model(prompt: str) -> str:
        if "More options" in prompt:
            return json.dumps({"action": "click", "index": 1, "reason": "open menu"})
        if 'Dialog: "Delete post?"' in prompt:
            return json.dumps({"action": "request_commit", "index": 1, "reason": "confirm"})
        if 'Dialog: "Options"' in prompt:
            page.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
            return json.dumps({"action": "wait", "ms": 0, "reason": "open confirm"})
        return json.dumps({"action": "stop", "reason": "done"})

    connector, _repo, user_id = _make_connector_with_page(page, nav_model=_commit_model)

    # Patch goto so the deletion_confirmed_indicator is NEVER shown (verify sees feed item = failed)
    original_goto = page.goto

    async def _goto_no_tombstone(url: str) -> None:
        await original_goto(url)
        # Ensure post appears present even after commit — simulates verify returning "failed"
        page.selectors.discard(TWITTER_SELECTORS.deletion_confirmed_indicator)
        if "/status/" in url:
            page.selectors.add(TWITTER_SELECTORS.feed_item_selector)
            page.selectors.add(TWITTER_SELECTORS.menu_button)

    page.goto = _goto_no_tombstone  # type: ignore[method-assign]

    result = await connector.delete_content(
        user_id=user_id,
        external_item_id="tw-noverify",
        source_url="https://x.com/alex/status/tw-noverify",
    )
    assert result.success is False
    assert result.error_code == "deletion_not_confirmed"
    assert page.close_count == 1


async def test_page_closed_after_unknown_verification():
    """Agent commits but verify cannot determine state → page.close() called exactly once."""
    import json

    page = MockBrowserPage()
    page.logged_in = True

    async def _commit_model(prompt: str) -> str:
        if "More options" in prompt:
            return json.dumps({"action": "click", "index": 1, "reason": "open menu"})
        if 'Dialog: "Delete post?"' in prompt:
            return json.dumps({"action": "request_commit", "index": 1, "reason": "confirm"})
        if 'Dialog: "Options"' in prompt:
            page.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
            return json.dumps({"action": "wait", "ms": 0, "reason": "open confirm"})
        return json.dumps({"action": "stop", "reason": "done"})

    connector, _repo, user_id = _make_connector_with_page(page, nav_model=_commit_model)

    # Only override goto AFTER commit: committed URL shows neither tombstone nor feed item (unknown).
    original_goto = page.goto

    async def _goto_empty_post_commit(url: str) -> None:
        if url in page.deleted_urls:
            # Verify navigation — simulate ambiguous post-delete page (no tombstone, no feed item).
            page.url = url
            page.selectors.clear()
            if page.logged_in:
                page.selectors.add(TWITTER_SELECTORS.authenticated_indicator)
        else:
            await original_goto(url)

    page.goto = _goto_empty_post_commit  # type: ignore[method-assign]

    result = await connector.delete_content(
        user_id=user_id,
        external_item_id="tw-unk",
        source_url="https://x.com/alex/status/tw-unk",
    )
    assert result.success is False
    assert result.error_code == "deletion_unverified"
    assert page.close_count == 1


async def test_page_closed_on_success():
    """Happy-path deletion → page.close() still called exactly once after success."""
    import json

    page = MockBrowserPage()
    page.logged_in = True

    async def _nav_model(prompt: str) -> str:
        if "More options" in prompt:
            return json.dumps({"action": "click", "index": 1, "reason": "open menu"})
        if 'Dialog: "Delete post?"' in prompt:
            return json.dumps({"action": "request_commit", "index": 1, "reason": "confirm"})
        if 'Dialog: "Options"' in prompt:
            page.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
            return json.dumps({"action": "wait", "ms": 0, "reason": "open confirm"})
        return json.dumps({"action": "stop", "reason": "done"})

    connector, _repo, user_id = _make_connector_with_page(page, nav_model=_nav_model)
    result = await connector.delete_content(
        user_id=user_id,
        external_item_id="tw-ok",
        source_url="https://x.com/alex/status/tw-ok",
    )
    assert result.success is True
    assert page.close_count == 1

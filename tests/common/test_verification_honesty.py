"""Tests for Item 11: structural verification, view disagreement, single-session batch diff, and lock deferral."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import TWITTER_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import ContentType, PlatformSlug, VerificationOutcome
from backend.security.encryption import TokenEncryptor
from backend.security.rate_limiter import PlatformRateLimiter
from backend.security.vault import CredentialProvider, encode_persistent_profile_state


class _BatchVerifyPage:
    def __init__(self, *, visible_urls: set[str], cookies: list[dict], profile_items=None):
        self.url = TWITTER_SELECTORS.home_url
        self._visible_urls = set(visible_urls)
        self._cookies = cookies
        self._profile_items = profile_items if profile_items is not None else []
        self.closed = False
        self.navigated: list[str] = []

    async def goto(self, url: str) -> None:
        self.url = url
        self.navigated.append(url)

    async def refresh_url(self) -> str:
        return self.url

    async def get_context_cookies(self) -> list[dict]:
        return list(self._cookies)

    async def has_selector(self, selector: str) -> bool:
        if selector == TWITTER_SELECTORS.authenticated_indicator:
            return True
        if selector == TWITTER_SELECTORS.feed_item_selector:
            return self.url in self._visible_urls
        return False

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        return list(self._profile_items[:max_items])

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        _ = selector
        return "owner"

    async def close(self) -> None:
        self.closed = True

    def close_background(self) -> None:
        self.closed = True


def _setup_connector(tmp_path: Path, *, page_factory, transport):
    repo = InMemoryRepository()
    user_id = uuid4()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    pdir = tmp_path / "persistent" / user_id.hex / "twitter"
    pdir.mkdir(parents=True, exist_ok=True)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )
    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=page_factory)
    limiter = PlatformRateLimiter(default_max_calls=50, window_seconds=900, repo=repo)
    connector = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=encryptor),
        session_manager=mgr,
        public_transport=transport,
        rate_limiter=limiter,
    )
    return repo, user_id, mgr, connector, pdir


def _valid_x_cookies():
    return [
        {
            "name": "auth_token",
            "value": "valid_tok",
            "domain": ".x.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    ]


@pytest.mark.asyncio
async def test_404_with_login_wall_body_yields_inconclusive(tmp_path: Path):
    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="<html><body>Please log in to continue viewing</body></html>")

    _, user_id, mgr, connector, _ = _setup_connector(
        tmp_path,
        page_factory=lambda _p: _BatchVerifyPage(visible_urls=set(), cookies=_valid_x_cookies()),
        transport=httpx.MockTransport(_handler),
    )
    res = await connector.verify_item_removal(
        external_item_id="1",
        source_url="https://x.com/owner/status/1",
        user_id=user_id,
    )
    assert res.outcome == VerificationOutcome.INCONCLUSIVE
    mgr.release_all_locks()


@pytest.mark.asyncio
async def test_public_gone_410_and_authed_visible_yields_visibility_changed(tmp_path: Path):
    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(410, text="Gone")

    url = "https://x.com/owner/status/2"
    _, user_id, mgr, connector, _ = _setup_connector(
        tmp_path,
        page_factory=lambda _p: _BatchVerifyPage(visible_urls={url}, cookies=_valid_x_cookies()),
        transport=httpx.MockTransport(_handler),
    )
    res = await connector.verify_item_removal(
        external_item_id="2",
        source_url=url,
        user_id=user_id,
    )
    assert res.outcome == VerificationOutcome.VISIBILITY_CHANGED
    assert res.http_status == 410
    mgr.release_all_locks()


@pytest.mark.asyncio
async def test_batch_verification_of_five_items_opens_one_browser_session(tmp_path: Path):
    launches = 0

    def _factory(_p: Path):
        nonlocal launches
        launches += 1
        return _BatchVerifyPage(
            visible_urls={"https://x.com/owner/status/103"},
            cookies=_valid_x_cookies(),
            profile_items=[
                DiscoveredItem(
                    external_item_id="103",
                    content_type=ContentType.POST,
                    source_url="https://x.com/owner/status/103",
                    text_content="Still visible in authed profile",
                    author_handle="owner",
                )
            ],
        )

    def _handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not found")

    _, user_id, mgr, connector, _ = _setup_connector(
        tmp_path,
        page_factory=_factory,
        transport=httpx.MockTransport(_handler),
    )
    batch = [
        {"external_item_id": str(i), "source_url": f"https://x.com/owner/status/{i}"}
        for i in range(100, 105)
    ]
    results = await connector.verify_batch_removals(items=batch, user_id=user_id)
    assert launches == 1
    assert len(results) == 5
    by_url = {u: r for u, r in results.items()}
    assert by_url["https://x.com/owner/status/103"].outcome == VerificationOutcome.VISIBILITY_CHANGED
    assert by_url["https://x.com/owner/status/100"].outcome == VerificationOutcome.CONFIRMED_REMOVED
    mgr.release_all_locks()


@pytest.mark.asyncio
async def test_verification_deferred_when_profile_lock_held(tmp_path: Path):
    _, user_id, mgr, connector, pdir = _setup_connector(
        tmp_path,
        page_factory=lambda _p: _BatchVerifyPage(visible_urls=set(), cookies=_valid_x_cookies()),
        transport=httpx.MockTransport(lambda _r: httpx.Response(404, text="Not found")),
    )
    lock = mgr.acquire_profile_lock(pdir)
    try:
        res = await connector.verify_item_removal(
            external_item_id="99",
            source_url="https://x.com/owner/status/99",
            user_id=user_id,
        )
        assert res.outcome == VerificationOutcome.INCONCLUSIVE
        assert "lock" in res.notes.lower() or "deferred" in res.notes.lower()
    finally:
        lock.release()

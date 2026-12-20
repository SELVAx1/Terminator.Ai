"""Tests for profile extraction diagnostics, outside-main grids, Reels/TV, login walls, and empty profiles."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import (
    BrowserChallengeError,
    BrowserSessionConnector,
)
from backend.integrations.social_media.browser.playwright_page import (
    PlaywrightBrowserPage,
    _derive_item_id,
)
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import LoginOutcome, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider


class _FakeInnerDOMPage:
    """Simulates inner Playwright page evaluate calls for diagnostics and anchor extraction."""

    def __init__(
        self,
        *,
        url: str,
        diag_payload: dict,
        extracted_rows: list[dict] | None = None,
    ) -> None:
        self.url = url
        self._diag = diag_payload
        self._rows = extracted_rows if extracted_rows is not None else []
        self.scroll_calls = 0

    async def evaluate(self, script: str, *args):
        _ = args
        if "scrollTo" in script:
            self.scroll_calls += 1
            return self.scroll_calls
        if "ready_state" in script:
            return dict(self._diag)
        return list(self._rows)

    async def wait_for_timeout(self, ms: int) -> None:
        _ = ms


def _build_pw_wrapper(inner: _FakeInnerDOMPage) -> PlaywrightBrowserPage:
    pw = PlaywrightBrowserPage.__new__(PlaywrightBrowserPage)
    pw._url = inner.url
    pw._context = None
    pw._page = inner
    pw.last_empty_reason = None
    pw.last_empty_message = None
    pw.last_screens_read = 0

    async def _on_loop(coro):
        return await coro

    async def _ensure():
        return inner

    async def _hydrate(_cookies, _origins=None) -> None:
        return None

    async def _goto(url: str) -> None:
        inner.url = url
        pw._url = url

    async def _has_selector(sel: str) -> bool:
        return sel == INSTAGRAM_SELECTORS.authenticated_indicator

    async def _get_cookies() -> list[dict]:
        return [
            {
                "name": "sessionid",
                "value": "valid_sess",
                "domain": ".instagram.com",
                "path": "/",
                "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
            }
        ]

    async def _get_handle(_sel: str = "") -> str | None:
        return "https://www.instagram.com/handle_a/"

    async def _refresh_url() -> str:
        pw._url = inner.url
        return inner.url

    async def _close() -> None:
        return None

    pw._on_pw_loop = _on_loop  # type: ignore[assignment]
    pw._ensure_page_inner = _ensure  # type: ignore[assignment]
    pw.hydrate_session = _hydrate  # type: ignore[assignment]
    pw.goto = _goto  # type: ignore[assignment]
    pw.has_selector = _has_selector  # type: ignore[assignment]
    pw.get_context_cookies = _get_cookies  # type: ignore[assignment]
    pw.get_authenticated_handle = _get_handle  # type: ignore[assignment]
    pw.refresh_url = _refresh_url  # type: ignore[assignment]
    pw.close = _close  # type: ignore[assignment]
    return pw


def _build_connector(tmp_path: Path, page: PlaywrightBrowserPage):
    repo = InMemoryRepository()
    user_id = uuid4()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    state = json.dumps(
        {
            "cookies": [
                {
                    "name": "sessionid",
                    "value": "valid_sess",
                    "domain": ".instagram.com",
                    "path": "/",
                    "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
                }
            ],
            "origins": [],
        }
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=encryptor.encrypt(state),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        last_verified_at=datetime.now(UTC),
        expiry_source="cookie",
    )
    sessions = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        page_factory=lambda _p: page,
    )
    connector = BrowserSessionConnector(
        selectors=INSTAGRAM_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=encryptor),
        session_manager=sessions,
    )
    return user_id, connector


@pytest.mark.asyncio
async def test_grid_outside_main_still_yields_items_and_logs_diagnostics(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "complete",
            "p_all": 2,
            "reel_all": 0,
            "tv_all": 0,
            "p_main": 0,
            "reel_main": 0,
            "tv_main": 0,
            "article_count": 0,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
        extracted_rows=[
            {
                "source_url": "https://www.instagram.com/p/OUTSIDE1/",
                "author_handle": "handle_a",
                "text": "Photo caption from img alt",
            },
            {
                "source_url": "https://www.instagram.com/p/OUTSIDE2/",
                "author_handle": "handle_a",
                "text": "Second photo caption",
            },
        ],
    )
    pw = _build_pw_wrapper(inner)
    user_id, connector = _build_connector(tmp_path, pw)

    with caplog.at_level(logging.INFO):
        items = await connector.discover_content(user_id=user_id, max_items=20)

    assert [i.external_item_id for i in items] == ["OUTSIDE1", "OUTSIDE2"]
    assert items[0].text_content == "Photo caption from img alt"
    assert items[0].metadata["owner_handle"] == "handle_a"
    assert inner.scroll_calls >= 1
    assert "profile_diagnostics" in caplog.text
    assert "p_all=2" in caplog.text
    assert "p_main=0" in caplog.text
    assert "article_count=0" in caplog.text
    assert "ready_state=complete" in caplog.text
    assert "url_contains_handle=True" in caplog.text


@pytest.mark.asyncio
async def test_reel_and_tv_links_are_discovered(tmp_path: Path):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "complete",
            "p_all": 0,
            "reel_all": 1,
            "tv_all": 1,
            "p_main": 0,
            "reel_main": 1,
            "tv_main": 0,
            "article_count": 0,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
        extracted_rows=[
            {
                "source_url": "https://www.instagram.com/reel/REEL987/",
                "author_handle": "handle_a",
                "text": "Reel alt caption",
            },
            {
                "source_url": "https://www.instagram.com/tv/IGTV654/",
                "author_handle": "handle_a",
                "text": "TV video caption",
            },
        ],
    )
    pw = _build_pw_wrapper(inner)
    user_id, connector = _build_connector(tmp_path, pw)

    items = await connector.discover_content(user_id=user_id, max_items=20)
    assert [i.external_item_id for i in items] == ["REEL987", "IGTV654"]
    assert _derive_item_id("https://www.instagram.com/reel/REEL987/") == "REEL987"
    assert _derive_item_id("https://www.instagram.com/tv/IGTV654/") == "IGTV654"


@pytest.mark.asyncio
async def test_login_wall_on_profile_produces_error_not_zero_items(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "complete",
            "p_all": 0,
            "reel_all": 0,
            "tv_all": 0,
            "p_main": 0,
            "reel_main": 0,
            "tv_main": 0,
            "article_count": 0,
            "login_wall_marker": True,
            "challenge_marker": False,
        },
    )
    pw = _build_pw_wrapper(inner)
    user_id, connector = _build_connector(tmp_path, pw)

    with caplog.at_level(logging.INFO), pytest.raises(BrowserChallengeError) as exc_info:
        await connector.discover_content(user_id=user_id, max_items=20)

    assert exc_info.value.outcome == LoginOutcome.FAILED
    assert "login wall" in str(exc_info.value).lower()
    assert "login_wall=True" in caplog.text


@pytest.mark.asyncio
async def test_challenge_marker_on_profile_produces_needs_user(tmp_path: Path):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "complete",
            "p_all": 0,
            "reel_all": 0,
            "tv_all": 0,
            "p_main": 0,
            "reel_main": 0,
            "tv_main": 0,
            "article_count": 0,
            "login_wall_marker": False,
            "challenge_marker": True,
        },
    )
    pw = _build_pw_wrapper(inner)
    user_id, connector = _build_connector(tmp_path, pw)

    with pytest.raises(BrowserChallengeError) as exc_info:
        await connector.discover_content(user_id=user_id, max_items=20)

    assert exc_info.value.outcome == LoginOutcome.NEEDS_USER
    assert "challenge" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_genuinely_empty_profile_returns_zero_with_explicit_reason(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "complete",
            "p_all": 0,
            "reel_all": 0,
            "tv_all": 0,
            "p_main": 0,
            "reel_main": 0,
            "tv_main": 0,
            "article_count": 0,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
        extracted_rows=[],
    )
    pw = _build_pw_wrapper(inner)
    user_id, connector = _build_connector(tmp_path, pw)

    with caplog.at_level(logging.INFO):
        items = await connector.discover_content(user_id=user_id, max_items=20)

    assert items == []
    assert pw.last_empty_reason == "genuinely_no_posts"
    assert "zero post links" in (pw.last_empty_message or "").lower()
    assert "profile_diagnostics" in caplog.text
    assert "discovery_empty" in caplog.text
    assert "genuinely_no_posts" in caplog.text

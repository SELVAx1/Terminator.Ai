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
        self.ready_polls = 0
        self.ready_sequence: list[dict] | None = None
        self.load_state_calls: list[str] = []
        self.raise_networkidle: bool = False

    async def evaluate(self, script: str, *args):
        _ = args
        if "scrollTo" in script:
            self.scroll_calls += 1
            return self.scroll_calls
        if "has_profile_root" in script and "p_all" not in script:
            self.ready_polls += 1
            if self.ready_sequence:
                idx = min(self.ready_polls - 1, len(self.ready_sequence) - 1)
                return dict(self.ready_sequence[idx])
            return {
                "ready_state": self._diag.get("ready_state", "complete"),
                "has_header": self._diag.get("has_header", True),
                "has_profile_root": self._diag.get("has_profile_root", True),
                "login_wall_marker": self._diag.get("login_wall_marker", False),
                "challenge_marker": self._diag.get("challenge_marker", False),
            }
        if "ready_state" in script:
            return dict(self._diag)
        return list(self._rows)

    async def wait_for_load_state(self, state: str, timeout: int = 5000) -> None:
        _ = timeout
        self.load_state_calls.append(state)
        if state == "networkidle" and self.raise_networkidle:
            raise TimeoutError("networkidle timed out")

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
            "anchor_total": 12,
            "body_text_length": 180,
            "document_title": "handle_a (@handle_a) • Instagram photos and videos",
            "has_header": True,
            "has_profile_root": True,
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
    assert "profile_diagnostics_empty_load" in caplog.text
    assert "anchor_total=12" in caplog.text
    assert "body_text_length=180" in caplog.text
    assert "has_header=True" in caplog.text
    assert "discovery_empty" in caplog.text
    assert "genuinely_no_posts" in caplog.text


@pytest.mark.asyncio
async def test_interactive_then_complete_yields_items_on_second_check(tmp_path: Path):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "complete",
            "p_all": 1,
            "reel_all": 0,
            "tv_all": 0,
            "p_main": 1,
            "reel_main": 0,
            "tv_main": 0,
            "article_count": 0,
            "has_header": True,
            "has_profile_root": True,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
        extracted_rows=[
            {
                "source_url": "https://www.instagram.com/p/LATE1/",
                "author_handle": "handle_a",
                "text": "Loaded after interactive",
            }
        ],
    )
    inner.ready_sequence = [
        {
            "ready_state": "interactive",
            "has_header": False,
            "has_profile_root": False,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
        {
            "ready_state": "complete",
            "has_header": True,
            "has_profile_root": True,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
    ]
    inner.raise_networkidle = True
    pw = _build_pw_wrapper(inner)
    user_id, connector = _build_connector(tmp_path, pw)

    items = await connector.discover_content(user_id=user_id, max_items=20)
    assert [i.external_item_id for i in items] == ["LATE1"]
    assert inner.ready_polls == 2
    assert "networkidle" in inner.load_state_calls


@pytest.mark.asyncio
async def test_never_reaches_complete_produces_page_not_ready_not_genuinely_no_posts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "interactive",
            "p_all": 0,
            "reel_all": 0,
            "tv_all": 0,
            "p_main": 0,
            "reel_main": 0,
            "tv_main": 0,
            "article_count": 0,
            "has_header": False,
            "has_profile_root": False,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
        extracted_rows=[],
    )
    pw = _build_pw_wrapper(inner)
    pw_orig_wait = pw.wait_for_profile_ready

    async def _fast_wait():
        return await pw_orig_wait(timeout_ms=30, network_idle_timeout_ms=10, poll_interval_ms=10)

    pw.wait_for_profile_ready = _fast_wait  # type: ignore[assignment]
    user_id, connector = _build_connector(tmp_path, pw)

    with caplog.at_level(logging.INFO), pytest.raises(BrowserChallengeError) as exc_info:
        await connector.discover_content(user_id=user_id, max_items=20)

    assert exc_info.value.outcome == LoginOutcome.FAILED
    assert "page_not_ready" in str(exc_info.value).lower()
    assert pw.last_empty_reason == "page_not_ready"
    assert "genuinely_no_posts" not in caplog.text


@pytest.mark.asyncio
async def test_discovery_exception_still_closes_page_and_releases_lock(tmp_path: Path):
    inner = _FakeInnerDOMPage(
        url="https://www.instagram.com/handle_a/",
        diag_payload={
            "final_url": "https://www.instagram.com/handle_a/",
            "ready_state": "complete",
            "p_all": 1,
            "reel_all": 0,
            "tv_all": 0,
            "p_main": 1,
            "reel_main": 0,
            "tv_main": 0,
            "article_count": 0,
            "has_header": True,
            "has_profile_root": True,
            "login_wall_marker": False,
            "challenge_marker": False,
        },
    )
    pw = _build_pw_wrapper(inner)
    closed = {"count": 0}

    async def _track_close() -> None:
        closed["count"] += 1

    async def _boom(max_items: int = 50):
        _ = max_items
        raise RuntimeError("boom during extraction")

    pw.close = _track_close  # type: ignore[assignment]
    pw.extract_feed_items = _boom  # type: ignore[assignment]
    user_id, connector = _build_connector(tmp_path, pw)

    with pytest.raises(RuntimeError, match="boom during extraction"):
        await connector.discover_content(user_id=user_id, max_items=20)

    assert closed["count"] == 1
    assert connector._sessions.get_active_page(user_id, PlatformSlug.INSTAGRAM) is None
    # Profile lock must be released so a subsequent acquisition succeeds immediately.
    pdir = connector._sessions.profile_path(user_id, PlatformSlug.INSTAGRAM)
    lock = connector._sessions.acquire_profile_lock(pdir)
    lock.release()


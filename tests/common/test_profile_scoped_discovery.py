"""Regression tests for profile-scoped discovery and handle resolution."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import (
    BrowserChallengeError,
    BrowserSessionConnector,
)
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import ContentType, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider


class _ProfileScopedFakePage:
    def __init__(
        self,
        *,
        cookies: list[dict],
        lookup_username: str | None = None,
        nav_handle: str | None = None,
        items: list[DiscoveredItem] | None = None,
        redirect_to: str | None = None,
    ) -> None:
        self.url = "about:blank"
        self.visited_urls: list[str] = []
        self.extract_calls = 0
        self.lookup_calls = 0
        self._cookies = cookies
        self._lookup_username = lookup_username
        self._nav_handle = nav_handle
        self._items = items or []
        self._redirect_to = redirect_to

    async def refresh_url(self) -> str:
        return self.url

    async def goto(self, url: str) -> None:
        self.visited_urls.append(url)
        if self._redirect_to and url != INSTAGRAM_SELECTORS.home_url:
            self.url = self._redirect_to
        else:
            self.url = url

    async def has_selector(self, selector: str) -> bool:
        return selector == INSTAGRAM_SELECTORS.authenticated_indicator

    async def get_context_cookies(self) -> list[dict]:
        return list(self._cookies)

    async def lookup_handle_by_user_id(self, platform: str, user_id_value: str) -> str | None:
        self.lookup_calls += 1
        if platform == "instagram" and user_id_value:
            return self._lookup_username
        return None

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        _ = selector
        return self._nav_handle

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        self.extract_calls += 1
        return list(self._items[:max_items])

    async def close(self) -> None:
        return None


def _build_ig_connector(tmp_path: Path, page: _ProfileScopedFakePage):
    repo = InMemoryRepository()
    user_id = uuid4()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    state = json.dumps({"cookies": page._cookies, "origins": []})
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


def _ig_cookies(*, include_ds_user_id: bool = True) -> list[dict]:
    exp = (datetime.now(UTC) + timedelta(days=30)).timestamp()
    cookies = [
        {
            "name": "sessionid",
            "value": "ig_valid_session_val",
            "domain": ".instagram.com",
            "path": "/",
            "expires": exp,
        }
    ]
    if include_ds_user_id:
        cookies.append(
            {
                "name": "ds_user_id",
                "value": "123456789",
                "domain": ".instagram.com",
                "path": "/",
                "expires": exp,
            }
        )
    return cookies


@pytest.mark.asyncio
async def test_instagram_discovery_scopes_to_handle_a_and_discards_handle_b(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    page = _ProfileScopedFakePage(
        cookies=_ig_cookies(include_ds_user_id=True),
        lookup_username="handle_a",
        nav_handle=None,
        items=[
            DiscoveredItem(
                external_item_id="post-a-1",
                content_type=ContentType.POST,
                source_url="https://www.instagram.com/handle_a/p/AAA111/",
                text_content="Own post by handle_a",
                author_handle="handle_a",
            ),
            DiscoveredItem(
                external_item_id="post-b-1",
                content_type=ContentType.POST,
                source_url="https://www.instagram.com/handle_b/p/BBB222/",
                text_content="Other user post by handle_b",
                author_handle="handle_b",
            ),
        ],
    )
    user_id, connector = _build_ig_connector(tmp_path, page)

    with caplog.at_level(logging.INFO):
        discovered = await connector.discover_content(user_id=user_id, max_items=20)

    # Explicitly navigated to handle_a's profile URL before enumerating
    assert "https://www.instagram.com/handle_a/" in page.visited_urls
    assert page.extract_calls == 1
    assert "handle_a" in caplog.text
    assert "cookie_ds_user_id" in caplog.text

    # Only handle_a posts survive; handle_b is discarded with a warning
    assert [i.external_item_id for i in discovered] == ["post-a-1"]
    assert discovered[0].author_handle == "handle_a"
    assert discovered[0].metadata["owner_handle"] == "handle_a"
    assert discovered[0].metadata["authenticated_session_handle"] == "handle_a"
    assert "handle_b" in caplog.text


@pytest.mark.asyncio
async def test_unresolvable_handle_fails_closed_and_enumerates_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    page = _ProfileScopedFakePage(
        cookies=_ig_cookies(include_ds_user_id=True),
        lookup_username=None,
        nav_handle=None,
        items=[
            DiscoveredItem(
                external_item_id="post-stranger",
                content_type=ContentType.POST,
                source_url="https://www.instagram.com/stranger/p/XYZ/",
                text_content="Stranger post on feed",
                author_handle="stranger",
            )
        ],
    )
    user_id, connector = _build_ig_connector(tmp_path, page)

    with caplog.at_level(logging.WARNING), pytest.raises(BrowserChallengeError) as exc_info:
        await connector.discover_content(user_id=user_id, max_items=20)

    assert "handle" in str(exc_info.value).lower()
    assert page.extract_calls == 0
    assert page.visited_urls == [INSTAGRAM_SELECTORS.home_url]


@pytest.mark.asyncio
async def test_discovery_aborts_if_browser_lands_on_home_feed_or_explore(tmp_path: Path):
    for bad_url in ("https://www.instagram.com/", "https://www.instagram.com/explore/"):
        page = _ProfileScopedFakePage(
            cookies=_ig_cookies(include_ds_user_id=False),
            nav_handle="https://www.instagram.com/handle_a/",
            redirect_to=bad_url,
            items=[
                DiscoveredItem(
                    external_item_id="post-a-1",
                    content_type=ContentType.POST,
                    source_url="https://www.instagram.com/handle_a/p/AAA111/",
                    text_content="Should never be read from feed/explore",
                    author_handle="handle_a",
                )
            ],
        )
        user_id, connector = _build_ig_connector(tmp_path, page)

        with pytest.raises(BrowserChallengeError) as exc_info:
            await connector.discover_content(user_id=user_id, max_items=20)

        assert "aborted" in str(exc_info.value).lower()
        assert page.extract_calls == 0


@pytest.mark.asyncio
async def test_nav_profile_link_skips_private_lookup_endpoint(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    page = _ProfileScopedFakePage(
        cookies=_ig_cookies(include_ds_user_id=True),
        lookup_username="handle_from_cookie",
        nav_handle="https://www.instagram.com/handle_from_nav/",
        items=[
            DiscoveredItem(
                external_item_id="post-nav-1",
                content_type=ContentType.POST,
                source_url="https://www.instagram.com/handle_from_nav/p/NAV111/",
                text_content="Own post by handle_from_nav",
                author_handle="handle_from_nav",
            )
        ],
    )
    user_id, connector = _build_ig_connector(tmp_path, page)

    with caplog.at_level(logging.INFO):
        discovered = await connector.discover_content(user_id=user_id, max_items=20)

    assert page.lookup_calls == 0
    assert [i.external_item_id for i in discovered] == ["post-nav-1"]
    assert discovered[0].metadata["owner_handle"] == "handle_from_nav"
    assert "handle=handle_from_nav" in caplog.text
    assert "source=nav_profile_link" in caplog.text
    assert "source=cookie_ds_user_id" not in caplog.text

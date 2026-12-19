"""Tests for Item 8: zero fabricated profile footprints and empty-feed cause diagnosis."""

import logging

import pytest

from backend.integrations.social_media.browser.playwright_page import PlaywrightBrowserPage
from backend.integrations.social_media.browser.session_manager import (
    SessionReconnectRequiredError,
)


class _FakeInnerPage:
    def __init__(self, *, url: str, body_text: str, eval_rows=None, raise_goto: bool = False):
        self.url = url
        self._body_text = body_text
        self._eval_rows = eval_rows if eval_rows is not None else []
        self._raise_goto = raise_goto

    async def evaluate(self, script: str, *args):
        _ = args
        if "document.body" in script:
            return {"url": self.url, "text": self._body_text, "has_password_input": "/login" in self.url}
        return self._eval_rows


def _make_pw_page(inner: _FakeInnerPage, *, raise_goto: bool = False) -> PlaywrightBrowserPage:
    pw = PlaywrightBrowserPage.__new__(PlaywrightBrowserPage)
    pw._url = inner.url
    pw.last_empty_reason = None
    pw.last_empty_message = None
    pw.last_screens_read = 0

    async def _on_loop(coro):
        return await coro

    async def _ensure():
        return inner

    async def _goto(url: str):
        if raise_goto:
            raise RuntimeError("navigation timeout")
        if "/accounts/login" in inner.url:
            return
        inner.url = url
        pw._url = url

    pw._on_pw_loop = _on_loop  # type: ignore[assignment]
    pw._ensure_page_inner = _ensure  # type: ignore[assignment]
    pw.goto = _goto  # type: ignore[assignment]
    return pw


@pytest.mark.asyncio
async def test_empty_profile_with_no_posts_marker_returns_empty_not_fabricated():
    inner = _FakeInnerPage(url="https://x.com/empty_user", body_text="No posts yet")
    pw = _make_pw_page(inner)

    items = await pw.extract_profile_items(username="empty_user", profile_url="https://x.com/empty_user")
    assert items == []
    assert pw.last_empty_reason == "genuinely_no_posts"


@pytest.mark.asyncio
async def test_empty_profile_with_content_but_zero_matches_flags_selector_mismatch(caplog):
    inner = _FakeInnerPage(
        url="https://x.com/some_user",
        body_text="Welcome to @some_user timeline with lots of visible posts rendered in new DOM",
    )
    pw = _make_pw_page(inner)

    with caplog.at_level(logging.WARNING):
        items = await pw.extract_profile_items(username="some_user", profile_url="https://x.com/some_user")

    assert items == []
    assert pw.last_empty_reason == "selector_mismatch"
    assert "selectors may need updating" in (pw.last_empty_message or "").lower()
    assert "selectors may need updating" in caplog.text.lower()


@pytest.mark.asyncio
async def test_empty_profile_on_login_wall_raises_reconnect_required():
    inner = _FakeInnerPage(
        url="https://www.instagram.com/accounts/login/",
        body_text="Log in to see photos and videos",
    )
    pw = _make_pw_page(inner)

    with pytest.raises(SessionReconnectRequiredError):
        await pw.extract_profile_items(username="someone", profile_url="https://www.instagram.com/someone/")


@pytest.mark.asyncio
async def test_empty_profile_page_load_failure_records_reason():
    inner = _FakeInnerPage(url="https://x.com/broken", body_text="")
    pw = _make_pw_page(inner, raise_goto=True)

    items = await pw.extract_profile_items(username="broken", profile_url="https://x.com/broken")
    assert items == []
    assert pw.last_empty_reason == "page_load_failed"

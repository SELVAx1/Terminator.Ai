"""Tests for Item 10: distinct Instagram delete selectors and zero Enter fallback on destructive clicks."""

import pytest

from backend.integrations.social_media.browser.playwright_page import PlaywrightBrowserPage
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS


def test_instagram_delete_menu_and_confirm_selectors_are_distinct():
    assert INSTAGRAM_SELECTORS.delete_menu_item != INSTAGRAM_SELECTORS.confirm_delete_button
    assert INSTAGRAM_SELECTORS.delete_menu_item
    assert INSTAGRAM_SELECTORS.confirm_delete_button


@pytest.mark.asyncio
async def test_destructive_click_never_falls_back_to_enter_key():
    pressed_keys: list[str] = []

    class _FailClickLocator:
        async def click(self, timeout: int = 10_000):
            _ = timeout
            raise RuntimeError("element intercepted")

    class _Keyboard:
        async def press(self, key: str):
            pressed_keys.append(key)

    class _RawPage:
        url = "https://www.instagram.com/p/abc/"
        keyboard = _Keyboard()

        async def wait_for_timeout(self, ms: int):
            _ = ms

    pw = PlaywrightBrowserPage.__new__(PlaywrightBrowserPage)
    pw._url = _RawPage.url

    async def _on_loop(coro):
        return await coro

    async def _ensure():
        return _RawPage()

    async def _resolve(_page, _sel):
        return _FailClickLocator()

    pw._on_pw_loop = _on_loop  # type: ignore[assignment]
    pw._ensure_page_inner = _ensure  # type: ignore[assignment]
    pw._resolve_locator = _resolve  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="click failed"):
        await pw.click(INSTAGRAM_SELECTORS.confirm_delete_button)

    assert "Enter" not in pressed_keys


@pytest.mark.asyncio
async def test_shared_text_delete_menu_and_confirm_perform_one_confirm_click():
    from backend.integrations.social_media.browser.playwright_page import (
        PlaywrightBrowserPage as _PBP,
    )

    clicks: list[str] = []

    class _MockLoc:
        def __init__(self, sel: str):
            self._sel = sel

        async def click(self, timeout: int = 10_000):
            _ = timeout
            clicks.append(self._sel)

    class _RawPage:
        url = "https://www.instagram.com/p/abc/"

        async def wait_for_timeout(self, ms: int):
            _ = ms

    pw = _PBP.__new__(_PBP)
    pw._url = _RawPage.url

    async def _on_loop(coro):
        return await coro

    async def _ensure():
        return _RawPage()

    async def _resolve(_page, sel: str):
        return _MockLoc(sel)

    pw._on_pw_loop = _on_loop  # type: ignore[assignment]
    pw._ensure_page_inner = _ensure  # type: ignore[assignment]
    pw._resolve_locator = _resolve  # type: ignore[assignment]

    await pw.click(INSTAGRAM_SELECTORS.delete_menu_item)
    await pw.click(INSTAGRAM_SELECTORS.confirm_delete_button)
    assert len(clicks) == 2
    assert clicks[0] != clicks[1]
    assert clicks.count(INSTAGRAM_SELECTORS.confirm_delete_button) == 1

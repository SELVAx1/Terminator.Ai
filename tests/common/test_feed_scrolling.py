"""Tests for Item 9: bounded scrolling during feed extraction and screens_read tracking."""

import pytest

from backend.integrations.social_media.browser.playwright_page import PlaywrightBrowserPage


class _ScrollableFakePage:
    def __init__(self, screens: list[list[dict]]) -> None:
        self.url = "https://x.com/alex"
        self._screens = screens
        self._idx = 0
        self.scroll_calls = 0

    async def evaluate(self, script: str, *args):
        _ = args
        if "scrollTo" in script:
            self.scroll_calls += 1
            if self._idx + 1 < len(self._screens):
                self._idx += 1
            return self._idx
        # Return all items visible up to current scroll screen
        out = []
        for s in self._screens[: self._idx + 1]:
            out.extend(s)
        return out

    async def wait_for_timeout(self, ms: int) -> None:
        _ = ms


def _make_pw(inner: _ScrollableFakePage) -> PlaywrightBrowserPage:
    pw = PlaywrightBrowserPage.__new__(PlaywrightBrowserPage)
    pw._url = inner.url
    pw.last_screens_read = 0

    async def _on_loop(coro):
        return await coro

    async def _ensure():
        return inner

    pw._on_pw_loop = _on_loop  # type: ignore[assignment]
    pw._ensure_page_inner = _ensure  # type: ignore[assignment]
    return pw


@pytest.mark.asyncio
async def test_extract_feed_items_scrolls_below_the_fold_and_records_screens():
    inner = _ScrollableFakePage(
        screens=[
            [{"source_url": "https://x.com/alex/status/1", "author_handle": "alex", "text": "post 1"}],
            [{"source_url": "https://x.com/alex/status/2", "author_handle": "alex", "text": "post 2"}],
            [{"source_url": "https://x.com/alex/status/3", "author_handle": "alex", "text": "post 3"}],
        ]
    )
    pw = _make_pw(inner)

    items = await pw.extract_feed_items(max_items=50)
    assert [i.external_item_id for i in items] == ["1", "2", "3"]
    assert pw.last_screens_read >= 3
    assert inner.scroll_calls >= 2


@pytest.mark.asyncio
async def test_extract_feed_items_stops_at_max_scrolls_cap():
    screens = [
        [{"source_url": f"https://x.com/alex/status/{i}", "author_handle": "alex", "text": f"p{i}"}]
        for i in range(25)
    ]
    inner = _ScrollableFakePage(screens=screens)
    pw = _make_pw(inner)

    items = await pw.extract_feed_items(max_items=50, max_scrolls=4)
    assert len(items) == 4
    assert pw.last_screens_read == 4

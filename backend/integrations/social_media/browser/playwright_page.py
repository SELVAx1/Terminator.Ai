"""Live Playwright BrowserPage adapter for ephemeral 0700 persistent Chromium contexts."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.session_manager import (
    SessionReconnectRequiredError,
)
from backend.schemas.domain import ContentType
from backend.security.sanitization import sanitize_challenge_url

logger = logging.getLogger(__name__)
REACHABILITY_PROBE_TIMEOUT_MS: int = 15_000
PROFILE_LOAD_WAIT_TIMEOUT_MS: int = 20_000
PROFILE_NETWORK_IDLE_TIMEOUT_MS: int = 5_000
T = TypeVar("T")

try:
    from playwright.async_api import Error as _PlaywrightError  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional extra
    _PlaywrightError = ()  # type: ignore[assignment,misc]

_BROWSER_SAFE_ERRORS: tuple[type[BaseException], ...] = (
    RuntimeError,
    TimeoutError,
    ValueError,
    OSError,
    *(() if _PlaywrightError == () else (_PlaywrightError,)),
)
_PERMALINK_RE = re.compile(r"/(?:status|p|reel|tv|posts|comments)/([A-Za-z0-9_-]+)")
_COMMA_OUTSIDE_QUOTES_RE = re.compile(r',(?=(?:[^"]*"[^"]*")*[^"]*$)')


def _split_selectors(selector: str) -> list[str]:
    parts = [s.strip() for s in _COMMA_OUTSIDE_QUOTES_RE.split(selector) if s.strip()]
    return parts or [selector]


def _derive_item_id(url: str) -> str:
    match = _PERMALINK_RE.search(url)
    if match:
        return match.group(1)
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _derive_handle(url: str) -> str | None:
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    if parts[0] in ("user", "u") and len(parts) > 1:
        return parts[1].lstrip("@")
    if parts[0] not in ("i", "explore", "home", "p", "reel", "tv"):
        return parts[0].lstrip("@")
    return None


class _PlaywrightLoopThread:
    """Hosts a ProactorEventLoop on Windows so uvicorn --reload SelectorEventLoop can drive Playwright."""

    def __init__(self) -> None:
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="pw-browser-loop")
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run_loop(self) -> None:
        loop = (
            asyncio.ProactorEventLoop()  # type: ignore[attr-defined]
            if os.name == "nt" and hasattr(asyncio, "ProactorEventLoop")
            else asyncio.new_event_loop()
        )
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    async def call(self, coro: Coroutine[Any, Any, T]) -> T:
        if self._loop is None:
            raise RuntimeError("Playwright event loop thread is not initialized.")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return await asyncio.wrap_future(fut)

    def stop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop = None


class PlaywrightBrowserPage:
    """Async Playwright wrapper implementing the BrowserSessionConnector page protocol."""

    def __init__(
        self,
        *,
        profile_dir: Path,
        headless: bool = True,
        playwright_starter: Callable[[], Any] | None = None,
    ) -> None:
        self._profile_dir = profile_dir
        self._headless = headless
        self._playwright_starter = playwright_starter
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None
        self._url: str = "about:blank"
        self.browser_channel: str = "unknown"
        self.last_reachability_status: int | None = None
        self.last_reachability_error: str | None = None
        self.last_reachability_elapsed_ms: int | None = None
        self.last_empty_reason: str | None = None
        self.last_empty_message: str | None = None
        self.last_screens_read: int = 0
        self._loop_thread: _PlaywrightLoopThread | None = (
            _PlaywrightLoopThread() if playwright_starter is None else None
        )

    async def _on_pw_loop(self, coro: Coroutine[Any, Any, T]) -> T:
        if self._loop_thread is not None:
            return await self._loop_thread.call(coro)
        return await coro

    @property
    def url(self) -> str:
        if self._page is not None and self._loop_thread is None:
            with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                self._url = str(self._page.url or self._url)
        return self._url

    async def refresh_url(self) -> str:
        """Read current live browser URL across the Playwright thread loop."""

        async def _do() -> str:
            if self._page is None:
                return self._url
            return str(self._page.url or self._url)

        with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
            self._url = await self._on_pw_loop(_do())
        return self._url

    async def _ensure_context_inner(self) -> Any:
        if self._context is not None:
            return self._context

        if self._playwright_starter is not None:
            self._pw = await self._playwright_starter()
        else:
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()

        self._profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._context = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                headless=self._headless,
                viewport={"width": 1280, "height": 840},
                channel="chrome",
            )
            self.browser_channel = "chrome"
        except (*_BROWSER_SAFE_ERRORS, TypeError) as exc:
            logger.warning(
                "Installed Chrome channel unavailable (%s); falling back to bundled Chromium.",
                type(exc).__name__,
            )
            self._context = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                headless=self._headless,
                viewport={"width": 1280, "height": 840},
            )
            self.browser_channel = "chromium"
        return self._context

    async def _ensure_page_inner(self) -> Any:
        if self._page is not None:
            return self._page

        ctx = await self._ensure_context_inner()
        pages = getattr(ctx, "pages", [])
        self._page = pages[0] if pages else await ctx.new_page()
        return self._page

    async def hydrate_session(
        self, cookies: list[dict[str, Any]], origins: list[dict[str, Any]] | None = None
    ) -> None:
        """Hydrate persistent 0700 Chromium context with validated cookies and origin localStorage."""

        async def _do() -> None:
            await self._ensure_page_inner()
            if cookies and hasattr(self._context, "add_cookies"):
                await self._context.add_cookies(cookies)
            if origins and hasattr(self._context, "add_init_script"):
                payload = json.dumps(origins)
                script = (
                    "(() => {"
                    f"const origins = {payload};"
                    "for (const entry of origins) {"
                    "  if (window.location.origin === entry.origin && Array.isArray(entry.localStorage)) {"
                    "    for (const kv of entry.localStorage) {"
                    "      try { window.localStorage.setItem(kv.name, kv.value); } catch (e) {}"
                    "    }"
                    "  }"
                    "}"
                    "})();"
                )
                await self._context.add_init_script(script)

        await self._on_pw_loop(_do())

    async def export_storage_state(self) -> dict[str, Any]:
        """Extract current Playwright storageState from the active browser context."""

        async def _do() -> dict[str, Any]:
            if self._context is None:
                return {"cookies": [], "origins": []}
            if hasattr(self._context, "storage_state"):
                state = await self._context.storage_state()
                return dict(state) if isinstance(state, dict) else {"cookies": [], "origins": []}
            cookies = list(getattr(self._context, "cookies", []))
            return {"cookies": cookies, "origins": []}

        with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
            return await self._on_pw_loop(_do())
        return {"cookies": [], "origins": []}

    async def get_context_cookies(self) -> list[dict[str, Any]]:
        """Read every cookie currently held by the browser context without URL/domain filtering."""

        async def _do() -> list[dict[str, Any]]:
            if self._context is None:
                logger.info("get_context_cookies: context is None; returning empty cookie list")
                return []
            if not hasattr(self._context, "cookies"):
                return []
            raw = (
                await self._context.cookies()
                if callable(self._context.cookies)
                else list(self._context.cookies)
            )
            return [dict(c) for c in (raw or []) if isinstance(c, dict)]

        try:
            return await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS as exc:
            logger.warning("get_context_cookies failed: %s: %s", type(exc).__name__, exc)
            return []

    async def check_reachability(
        self, url: str = "https://www.google.com/generate_204"
    ) -> bool:
        """Probe generate_204 via context.request (no page created/navigated) with 15s timeout."""
        timeout_ms = REACHABILITY_PROBE_TIMEOUT_MS
        self.last_reachability_status = None
        self.last_reachability_error = None
        self.last_reachability_elapsed_ms = None

        async def _launch_ctx() -> Any:
            return await self._ensure_context_inner()

        try:
            ctx = await self._on_pw_loop(_launch_ctx())
        except _BROWSER_SAFE_ERRORS as exc:
            err = f"{type(exc).__name__}: {exc}"
            self.last_reachability_error = err
            logger.info(
                "reachability_probe target_url=%s timeout_ms=%d outcome=unreachable elapsed_ms=0 status=none error=%s",
                url,
                timeout_ms,
                err,
            )
            return False

        logger.info(
            "reachability_probe starting target_url=%s timeout_ms=%d browser_channel=%s",
            url,
            timeout_ms,
            self.browser_channel,
        )

        async def _api_probe() -> tuple[int | None, int]:
            t0 = time.perf_counter()
            response = await ctx.request.get(url, timeout=timeout_ms)
            elapsed = max(1, int((time.perf_counter() - t0) * 1000))
            return getattr(response, "status", None), elapsed

        t_outer = time.perf_counter()
        try:
            status, elapsed_ms = await self._on_pw_loop(_api_probe())
            self.last_reachability_status = status
            self.last_reachability_elapsed_ms = elapsed_ms
            if status == 204:
                logger.info(
                    "reachability_probe outcome=reachable target_url=%s timeout_ms=%d elapsed_ms=%d status=%s browser_channel=%s",
                    url,
                    timeout_ms,
                    elapsed_ms,
                    status,
                    self.browser_channel,
                )
                return True
            err = f"UnexpectedHTTPStatus: HTTP {status} from {url}"
            self.last_reachability_error = err
            logger.info(
                "reachability_probe outcome=unreachable target_url=%s timeout_ms=%d elapsed_ms=%d status=%s browser_channel=%s error=%s",
                url,
                timeout_ms,
                elapsed_ms,
                status,
                self.browser_channel,
                err,
            )
            return False
        except _BROWSER_SAFE_ERRORS as exc:
            elapsed_ms = max(1, int((time.perf_counter() - t_outer) * 1000))
            err = f"{type(exc).__name__}: {exc}"
            self.last_reachability_elapsed_ms = elapsed_ms
            self.last_reachability_error = err
            logger.info(
                "reachability_probe outcome=unreachable target_url=%s timeout_ms=%d elapsed_ms=%d status=%s browser_channel=%s error=%s",
                url,
                timeout_ms,
                elapsed_ms,
                self.last_reachability_status,
                self.browser_channel,
                err,
            )
            return False

    async def goto(self, url: str) -> None:
        async def _do() -> str:
            page = await self._ensure_page_inner()
            await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
            await page.wait_for_timeout(500)
            return str(page.url or url)

        try:
            self._url = await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS as exc:
            detail = str(exc) or type(exc).__name__
            raise RuntimeError(f"Browser navigation failed: {detail}") from exc

    async def has_selector(self, selector: str) -> bool:
        parts = _split_selectors(selector)

        async def _do() -> bool:
            page = await self._ensure_page_inner()
            for part in parts:
                with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                    if await page.locator(part).first.count() > 0:
                        return True
            return False

        try:
            return await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS:
            return False

    async def _resolve_locator(self, page: Any, selector: str) -> Any:
        parts = _split_selectors(selector)
        if len(parts) > 1:
            for part in parts:
                cand = page.locator(part).first
                with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                    if await cand.count() > 0 and (
                        not hasattr(cand, "is_visible") or await cand.is_visible()
                    ):
                        return cand
        return page.locator(parts[0] if parts else selector).first

    async def fill_input(self, selector: str, value: str) -> None:
        async def _do(secret_val: str) -> None:
            page = await self._ensure_page_inner()
            loc = await self._resolve_locator(page, selector)
            await loc.wait_for(state="visible", timeout=10_000)
            await loc.fill(secret_val, timeout=15_000)

        try:
            await self._on_pw_loop(_do(value))
        except _BROWSER_SAFE_ERRORS as exc:
            # Never include secret value in any raised exception message
            clean_url = sanitize_challenge_url(self._url)
            raise RuntimeError(
                f"Browser input fill failed on '{selector}' at {clean_url}: {type(exc).__name__}"
            ) from None
        finally:
            value = ""
            del value

    async def click(self, selector: str) -> None:
        async def _do() -> str:
            page = await self._ensure_page_inner()
            loc = await self._resolve_locator(page, selector)
            try:
                await loc.click(timeout=10_000)
            except _BROWSER_SAFE_ERRORS:
                sel_lower = selector.lower()
                is_destructive = any(k in sel_lower for k in ("delete", "trash", "remove", "confirm"))
                if not is_destructive and "login" in sel_lower:
                    await page.keyboard.press("Enter")
                else:
                    raise
            await page.wait_for_timeout(800)
            return str(page.url or self._url)

        try:
            self._url = await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS as exc:
            detail = str(exc) or type(exc).__name__
            raise RuntimeError(f"Browser click failed on '{selector}': {detail}") from exc

    async def dismiss_cookie_banners(self) -> None:
        """Best-effort dismissal of common EU/platform cookie overlays before login interaction."""
        cookie_selectors = (
            'button:has-text("Allow all cookies")',
            'button:has-text("Accept all")',
            'button:has-text("Accept All")',
            'button:has-text("Decline optional cookies")',
        )

        async def _do() -> None:
            page = await self._ensure_page_inner()
            for sel in cookie_selectors:
                loc = page.locator(sel).first
                with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                    if await loc.count() > 0 and await loc.is_visible():
                        await loc.click(timeout=3_000)
                        await page.wait_for_timeout(400)
                        break

        with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
            await self._on_pw_loop(_do())

    async def wait_for_selector(self, selector: str, timeout_ms: int = 8_000) -> bool:
        parts = _split_selectors(selector)

        async def _do() -> bool:
            page = await self._ensure_page_inner()
            per_try = max(1_000, timeout_ms // max(1, len(parts)))
            for part in parts:
                with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                    await page.locator(part).first.wait_for(state="visible", timeout=per_try)
                    return True
            return False

        try:
            return await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS:
            return False

    async def screenshot_masked(self, mask_selectors: list[str]) -> bytes | None:
        if not mask_selectors:
            return None

        async def _do() -> bytes | None:
            page = await self._ensure_page_inner()
            masks = [page.locator(sel) for sel in mask_selectors]
            return await page.screenshot(mask=masks)

        try:
            return await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS:
            return None

    async def observe_dom(self, max_elements: int = 120) -> dict[str, Any]:
        """Extract open dialog, visible interactive elements, and wall markers for navigation_agent.

        ``max_elements`` is passed to the JS as the element stamp cap so that the Python
        normalisation cap (DEFAULT_MAX_ELEMENTS in navigation_agent) and the JS stamp cap
        are always the same value and cannot diverge.
        """
        observe_script = """
        (cap) => {
            document.querySelectorAll('[data-terminator-nav-idx]').forEach((n) => {
                n.removeAttribute('data-terminator-nav-idx');
            });
            const isVisible = (el) => {
                if (!el) return false;
                const style = window.getComputedStyle(el);
                if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
                    return false;
                }
                const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
                if (rect && rect.width === 0 && rect.height === 0) return false;
                return el.offsetParent !== null || (el.getClientRects && el.getClientRects().length > 0);
            };
            const nameOf = (el) => {
                const aria = (el.getAttribute('aria-label') || '').trim();
                if (aria) return aria.slice(0, 120);
                const title = (el.getAttribute('title') || '').trim();
                if (title) return title.slice(0, 120);
                const placeholder = (el.getAttribute('placeholder') || '').trim();
                if (placeholder) return placeholder.slice(0, 120);
                const img = el.querySelector ? el.querySelector('img[alt], svg[aria-label]') : null;
                if (img) {
                    const alt = (img.getAttribute('alt') || img.getAttribute('aria-label') || '').trim();
                    if (alt) return alt.slice(0, 120);
                }
                const txt = String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                return txt.slice(0, 120);
            };

            const dialogSelectors = '[role="alertdialog"], [role="dialog"], dialog[open], [aria-modal="true"]';
            const dialogs = Array.from(document.querySelectorAll(dialogSelectors)).filter(isVisible);
            const activeDialog = dialogs.length > 0 ? dialogs[dialogs.length - 1] : null;
            let dialogInfo = null;
            if (activeDialog) {
                const hEl = activeDialog.querySelector('h1, h2, h3, [role="heading"]');
                const heading = hEl ? String(hEl.innerText || '').trim().slice(0, 120) : '';
                const dBtns = Array.from(activeDialog.querySelectorAll('button, [role="button"]'))
                    .filter(isVisible)
                    .map(nameOf)
                    .filter(Boolean)
                    .slice(0, 10);
                dialogInfo = { heading, buttons: dBtns };
            }

            const interactiveSel = 'button, a[href], [role="button"], [role="menuitem"], [role="link"], [role="option"], [role="tab"], input, textarea, [tabindex="0"]';
            const nodes = Array.from(document.querySelectorAll(interactiveSel)).filter(isVisible);
            const elements = [];
            for (const el of nodes) {
                const name = nameOf(el);
                if (!name) continue;
                const role = (el.getAttribute('role') || el.tagName.toLowerCase()).toLowerCase();
                const inDialog = Boolean(activeDialog && activeDialog.contains(el));
                const style = window.getComputedStyle(el);
                const disabled = Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true';
                const clickable = !disabled && (!style || style.pointerEvents !== 'none');
                elements.push({
                    tag: el.tagName.toLowerCase(),
                    role,
                    name,
                    clickable,
                    in_dialog: inDialog,
                    _el: el,
                });
            }
            const ordered = activeDialog
                ? elements.filter((e) => e.in_dialog).concat(elements.filter((e) => !e.in_dialog))
                : elements;
            const capped = ordered.slice(0, cap);
            capped.forEach((entry, i) => {
                const idx = i + 1;
                entry._el.setAttribute('data-terminator-nav-idx', String(idx));
                entry.selector = '[data-terminator-nav-idx="' + String(idx) + '"]';
            });

            const bodyLower = String((document.body && document.body.innerText) || '').slice(0, 2000).toLowerCase();
            const hasPw = Boolean(document.querySelector('input[type="password"]'));
            const challenge = Boolean(
                document.querySelector(
                    'iframe[title*="reCAPTCHA" i], iframe[src*="captcha" i], iframe[src*="arkose" i], '
                    + 'input[name="verificationCode"], input[name="security_code"], '
                    + '[data-testid="challenge_container"]'
                )
            ) || /confirm it'?s you|unusual login attempt|verify your identity|enter security code|confirm you'?re not a robot/.test(bodyLower);
            const loginWall = hasPw
                || /log in to continue|please log in to continue|sign in to view|you must log in|log in to instagram/.test(bodyLower);

            return {
                url: String(window.location.href || ''),
                title: String(document.title || ''),
                dialog: dialogInfo,
                elements: capped.map(({ _el, ...rest }) => rest),
                login_wall: loginWall,
                challenge,
            };
        }
        """

        _cap = max(1, max_elements)

        async def _do() -> Any:
            page = await self._ensure_page_inner()
            return await page.evaluate(observe_script, _cap)

        try:
            snap = await self._on_pw_loop(_do())
            return dict(snap) if isinstance(snap, dict) else {"url": self._url, "title": "", "dialog": None, "elements": []}
        except _BROWSER_SAFE_ERRORS as exc:
            logger.warning("observe_dom failed: %s", type(exc).__name__)
            return {"url": self._url, "title": "", "dialog": None, "elements": []}

    async def click_observed(self, index: int, element: Any = None) -> None:
        """Click the exact observed element stamped with data-terminator-nav-idx (no Enter fallback)."""
        selector = f'[data-terminator-nav-idx="{index}"]'
        fallback_sel = getattr(element, "selector", "") if element is not None else ""

        async def _do() -> str:
            page = await self._ensure_page_inner()
            loc = page.locator(selector).first
            if fallback_sel and await loc.count() == 0:
                loc = await self._resolve_locator(page, fallback_sel)
            await loc.click(timeout=10_000)
            await page.wait_for_timeout(600)
            return str(page.url or self._url)

        try:
            self._url = await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS as exc:
            detail = str(exc) or type(exc).__name__
            raise RuntimeError(f"Observed click failed on index={index}: {detail}") from exc

    async def type_observed(self, index: int, text: str, element: Any = None) -> None:
        """Type text into the exact observed element stamped with data-terminator-nav-idx."""
        selector = f'[data-terminator-nav-idx="{index}"]'
        fallback_sel = getattr(element, "selector", "") if element is not None else ""

        async def _do() -> None:
            page = await self._ensure_page_inner()
            loc = page.locator(selector).first
            if fallback_sel and await loc.count() == 0:
                loc = await self._resolve_locator(page, fallback_sel)
            await loc.fill(text, timeout=10_000)

        try:
            await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS as exc:
            raise RuntimeError(f"Observed type failed on index={index}: {type(exc).__name__}") from None

    async def dismiss_dialog(self) -> None:
        """Dismiss an active modal/dialog safely via Escape."""

        async def _do() -> None:
            page = await self._ensure_page_inner()
            if hasattr(page, "keyboard"):
                await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)

        with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
            await self._on_pw_loop(_do())

    async def scroll(self, direction: str = "down") -> None:
        """Scroll the viewport up or down by one screen height."""
        sign = -1 if direction == "up" else 1
        scroll_js = f"() => {{ window.scrollBy(0, {sign} * Math.max(window.innerHeight || 600, 400)); }}"

        async def _do() -> None:
            page = await self._ensure_page_inner()
            await page.evaluate(scroll_js)
            await page.wait_for_timeout(400)

        with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
            await self._on_pw_loop(_do())

    async def wait_for_timeout(self, ms: int) -> None:
        async def _do() -> None:
            page = await self._ensure_page_inner()
            await page.wait_for_timeout(ms)

        with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
            await self._on_pw_loop(_do())

    async def lookup_handle_by_user_id(self, platform: str, user_id_value: str) -> str | None:
        """Resolve the authenticated account username via the platform's own user-info endpoint."""
        clean_id = str(user_id_value or "").strip()
        if not clean_id:
            return None
        if platform != "instagram" or not clean_id.isdigit():
            return None

        async def _do() -> str | None:
            if self._context is None or not hasattr(self._context, "request"):
                return None
            resp = await self._context.request.get(
                f"https://www.instagram.com/api/v1/users/{clean_id}/info/",
                headers={"X-IG-App-ID": "936619743392459"},
                timeout=10_000,
            )
            if getattr(resp, "status", None) != 200:
                return None
            data = await resp.json()
            if not isinstance(data, dict):
                return None
            user = data.get("user")
            if isinstance(user, dict) and user.get("username"):
                return str(user["username"]).strip()
            return None

        try:
            return await self._on_pw_loop(_do())
        except (*_BROWSER_SAFE_ERRORS, TypeError) as exc:
            logger.debug(
                "lookup_handle_by_user_id failed platform=%s error=%s",
                platform,
                type(exc).__name__,
            )
            return None

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        """Read the logged-in account handle or profile URL from the authenticated page DOM."""
        if not selector:
            return None

        async def _do() -> str | None:
            page = await self._ensure_page_inner()
            for candidate in _split_selectors(selector):
                with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                    loc = page.locator(candidate).first
                    if await loc.count() == 0:
                        continue
                    href = await loc.get_attribute("href")
                    if href:
                        return href if href.startswith("http") else f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}{href}"
                    inner_link = loc.locator("a[href]").first
                    if await inner_link.count() > 0:
                        inner_href = await inner_link.get_attribute("href")
                        if inner_href:
                            return (
                                inner_href
                                if inner_href.startswith("http")
                                else f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}{inner_href}"
                            )
            return None

        try:
            return await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS:
            return None

    async def wait_for_profile_ready(
        self,
        *,
        timeout_ms: int = PROFILE_LOAD_WAIT_TIMEOUT_MS,
        network_idle_timeout_ms: int = PROFILE_NETWORK_IDLE_TIMEOUT_MS,
        poll_interval_ms: int = 250,
    ) -> dict[str, Any]:
        """Wait for ready_state=complete, a profile root element, and bounded network idle."""
        ready_script = """
        () => {
            const bodyText = String((document.body && document.body.innerText) || '').slice(0, 2000);
            const bodyLower = bodyText.toLowerCase();
            const hasPw = Boolean(document.querySelector('input[type="password"]'));
            const hasChallenge = Boolean(
                document.querySelector(
                    'iframe[title*="reCAPTCHA" i], iframe[src*="captcha" i], iframe[src*="arkose" i], '
                    + 'input[name="verificationCode"], input[name="security_code"], '
                    + '[data-testid="challenge_container"]'
                )
            ) || /confirm it'?s you|unusual login attempt|verify your identity|enter security code|confirm you'?re not a robot/.test(bodyLower);
            const hasLogin = hasPw
                || /log in to continue|please log in to continue|sign in to view|you must log in|log in to instagram/.test(bodyLower);
            return {
                ready_state: String(document.readyState || ''),
                has_header: Boolean(document.querySelector('header')),
                has_profile_root: Boolean(
                    document.querySelector('header, main, [role="main"], article, a[href*="/p/"], a[href*="/reel/"], a[href*="/tv/"]')
                ),
                login_wall_marker: hasLogin,
                challenge_marker: hasChallenge,
            };
        }
        """
        deadline = time.monotonic() + (max(1, timeout_ms) / 1000.0)
        sleep_s = max(0.01, poll_interval_ms / 1000.0)
        last_snap: dict[str, Any] = {
            "ready_state": "unknown",
            "has_header": False,
            "has_profile_root": False,
            "login_wall_marker": False,
            "challenge_marker": False,
        }

        async def _poll_once() -> dict[str, Any]:
            page = await self._ensure_page_inner()
            raw = await page.evaluate(ready_script)
            return dict(raw) if isinstance(raw, dict) else {}

        while True:
            try:
                snap = await self._on_pw_loop(_poll_once())
                if snap:
                    last_snap = {**last_snap, **snap}
            except _BROWSER_SAFE_ERRORS as exc:
                logger.debug("wait_for_profile_ready poll error: %s", type(exc).__name__)

            state = str(last_snap.get("ready_state") or "").lower()
            has_root = bool(last_snap.get("has_profile_root"))
            is_wall = bool(last_snap.get("login_wall_marker") or last_snap.get("challenge_marker"))

            if state == "complete" and (has_root or is_wall):
                break
            if is_wall and state in ("complete", "interactive"):
                break
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(sleep_s)

        async def _wait_idle() -> None:
            page = await self._ensure_page_inner()
            if hasattr(page, "wait_for_load_state"):
                await page.wait_for_load_state("networkidle", timeout=network_idle_timeout_ms)

        try:
            await self._on_pw_loop(_wait_idle())
        except _BROWSER_SAFE_ERRORS as exc:
            # Tolerate networkidle timeouts on long-polling social sites.
            logger.debug(
                "wait_for_profile_ready networkidle tolerated (%s)",
                type(exc).__name__,
            )

        logger.info(
            "profile_ready_wait ready_state=%s has_profile_root=%s has_header=%s url=%s",
            last_snap.get("ready_state"),
            bool(last_snap.get("has_profile_root")),
            bool(last_snap.get("has_header")),
            sanitize_challenge_url(self._url),
        )
        return last_snap

    async def collect_profile_diagnostics(
        self,
        *,
        expected_profile_url: str,
        expected_handle: str,
    ) -> dict[str, Any]:
        """Collect and INFO-log DOM diagnostics on the navigated profile page before extraction."""
        diag_script = """
        () => {
            const countAll = (sel) => document.querySelectorAll(sel).length;
            const main = document.querySelector('main');
            const countMain = (sel) => (main ? main.querySelectorAll(sel).length : 0);
            const bodyText = String((document.body && document.body.innerText) || '');
            const bodySample = bodyText.slice(0, 2000);
            const bodyLower = bodySample.toLowerCase();
            const hasPw = Boolean(document.querySelector('input[type="password"]'));
            const hasHeader = Boolean(document.querySelector('header'));
            const hasProfileRoot = Boolean(
                document.querySelector('header, main, [role="main"], article, a[href*="/p/"], a[href*="/reel/"], a[href*="/tv/"]')
            );
            const hasChallengeMarker = Boolean(
                document.querySelector(
                    'iframe[title*="reCAPTCHA" i], iframe[src*="captcha" i], iframe[src*="arkose" i], '
                    + 'input[name="verificationCode"], input[name="security_code"], '
                    + '[data-testid="challenge_container"]'
                )
            ) || /confirm it'?s you|unusual login attempt|verify your identity|enter security code|confirm you'?re not a robot/.test(bodyLower);
            const hasLoginMarker = hasPw
                || /log in to continue|please log in to continue|sign in to view|you must log in|log in to instagram/.test(bodyLower);
            return {
                final_url: String(window.location.href || ''),
                ready_state: String(document.readyState || ''),
                p_all: countAll('a[href*="/p/"]'),
                reel_all: countAll('a[href*="/reel/"]'),
                tv_all: countAll('a[href*="/tv/"]'),
                p_main: countMain('a[href*="/p/"]'),
                reel_main: countMain('a[href*="/reel/"]'),
                tv_main: countMain('a[href*="/tv/"]'),
                article_count: countAll('article'),
                anchor_total: countAll('a'),
                body_text_length: bodyText.trim().length,
                document_title: String(document.title || ''),
                has_header: hasHeader,
                has_profile_root: hasProfileRoot,
                login_wall_marker: hasLoginMarker,
                challenge_marker: hasChallengeMarker,
            };
        }
        """

        async def _do() -> Any:
            page = await self._ensure_page_inner()
            return await page.evaluate(diag_script)

        snap: dict[str, Any] = {}
        try:
            raw = await self._on_pw_loop(_do())
            if isinstance(raw, dict):
                snap = raw
        except _BROWSER_SAFE_ERRORS as exc:
            logger.warning(
                "profile_diagnostics probe_error=%s url=%s",
                type(exc).__name__,
                sanitize_challenge_url(self._url),
            )

        final_url = str(snap.get("final_url") or self._url or "")
        ready_state = str(snap.get("ready_state") or "unknown")
        handle_lower = expected_handle.lstrip("@").strip("/").lower()
        url_contains_handle = bool(handle_lower and handle_lower in final_url.lower())
        p_all = int(snap.get("p_all") or 0)
        reel_all = int(snap.get("reel_all") or 0)
        tv_all = int(snap.get("tv_all") or 0)
        p_main = int(snap.get("p_main") or 0)
        reel_main = int(snap.get("reel_main") or 0)
        tv_main = int(snap.get("tv_main") or 0)
        article_count = int(snap.get("article_count") or 0)
        anchor_total = int(snap.get("anchor_total") or 0)
        body_text_length = int(snap.get("body_text_length") or 0)
        document_title = str(snap.get("document_title") or "")
        has_header = bool(snap.get("has_header", False))
        has_profile_root = bool(snap.get("has_profile_root", has_header))
        final_url_lower = final_url.lower()
        url_login_wall = any(
            m in final_url_lower for m in ("/accounts/login", "/i/flow/login", "/login")
        )
        url_challenge = any(
            m in final_url_lower for m in ("/challenge", "/checkpoint", "/two_factor")
        )
        login_wall_marker = bool(snap.get("login_wall_marker")) or url_login_wall
        challenge_marker = bool(snap.get("challenge_marker")) or url_challenge

        diag = {
            "resolved_profile_url": expected_profile_url,
            "final_url": final_url,
            "url_contains_handle": url_contains_handle,
            "ready_state": ready_state,
            "p_all": p_all,
            "reel_all": reel_all,
            "tv_all": tv_all,
            "p_main": p_main,
            "reel_main": reel_main,
            "tv_main": tv_main,
            "article_count": article_count,
            "anchor_total": anchor_total,
            "body_text_length": body_text_length,
            "document_title": document_title,
            "has_header": has_header,
            "has_profile_root": has_profile_root,
            "login_wall_marker": login_wall_marker,
            "challenge_marker": challenge_marker,
        }
        logger.info(
            "profile_diagnostics resolved_profile_url=%s final_url=%s url_contains_handle=%s "
            "ready_state=%s has_profile_root=%s p_all=%d reel_all=%d tv_all=%d "
            "p_main=%d reel_main=%d tv_main=%d article_count=%d login_wall=%s challenge=%s",
            sanitize_challenge_url(expected_profile_url),
            sanitize_challenge_url(final_url),
            url_contains_handle,
            ready_state,
            has_profile_root,
            p_all,
            reel_all,
            tv_all,
            p_main,
            reel_main,
            tv_main,
            article_count,
            login_wall_marker,
            challenge_marker,
        )
        if ready_state.lower() == "complete" and p_all == 0:
            logger.info(
                "profile_diagnostics_empty_load final_url=%s anchor_total=%d "
                "body_text_length=%d document_title=%r has_header=%s has_profile_root=%s",
                sanitize_challenge_url(final_url),
                anchor_total,
                body_text_length,
                document_title,
                has_header,
                has_profile_root,
            )
        return diag

    async def extract_feed_items(
        self, max_items: int = 50, max_scrolls: int = 10
    ) -> list[DiscoveredItem]:
        script = """
        (limit) => {
            const origin = window.location.origin;
            const permalinkRe = /\\/(status|p|reel|tv|posts|comments)\\//;

            // Strategy 1: Article-based extraction (X, Facebook, Reddit, Instagram feeds).
            const nodes = Array.from(
                document.querySelectorAll('article, [role="article"], shreddit-post')
            );
            const articleRows = [];
            for (const el of nodes) {
                const links = Array.from(el.querySelectorAll('a[href]'))
                    .map((a) => a.getAttribute('href') || '')
                    .filter((h) => permalinkRe.test(h));
                if (links.length === 0) continue;
                const rawHref = links[0];
                const absUrl = rawHref.startsWith('http') ? rawHref : origin + rawHref;
                let authorHandle = el.getAttribute('author') || '';
                if (!authorHandle) {
                    const authorLinks = Array.from(el.querySelectorAll('a[href]'))
                        .map((a) => a.getAttribute('href') || '')
                        .filter((h) => {
                            if (!h || h.startsWith('#') || h.startsWith('javascript:')) return false;
                            if (/\\/(status|p|reel|tv|reels|posts|comments|explore|home|i|accounts|direct|login|r)\\//.test(h)) return false;
                            return /^\\/(user\\/|u\\/)?[A-Za-z0-9._-]+\\/?$/.test(h) || /^https?:\\/\\/[^/]+\\/(user\\/|u\\/)?[A-Za-z0-9._-]+\\/?$/.test(h);
                        });
                    authorHandle = authorLinks[0] || '';
                }
                const img = el.querySelector('img');
                const imgAlt = img ? (img.getAttribute('alt') || '') : '';
                articleRows.push({
                    source_url: absUrl,
                    author_handle: authorHandle || null,
                    text: ((el.innerText || '').trim() || imgAlt || absUrl).slice(0, 800),
                });
                if (articleRows.length >= limit) break;
            }
            if (articleRows.length > 0) {
                return articleRows;
            }

            // Strategy 2: Document-wide anchor extraction for Instagram /p/, /reel/, /tv/ grids
            // (not restricted to <main>, since markup varies across deployments).
            const pathParts = (window.location.pathname || '').split('/').filter(Boolean);
            const reserved = new Set(['home', 'explore', 'reels', 'accounts', 'direct', 'login', 'p', 'reel', 'tv', 'stories', 'r', 'i']);
            const profileHandle = (pathParts.length === 1 && !reserved.has(pathParts[0].toLowerCase())) ? pathParts[0] : null;
            const anchorNodes = Array.from(
                document.querySelectorAll('a[href*="/p/"], a[href*="/reel/"], a[href*="/tv/"]')
            );
            const seen = new Set();
            const anchorRows = [];
            for (const a of anchorNodes) {
                const rawHref = (a.getAttribute('href') || '').trim();
                if (!rawHref) continue;
                const absUrl = rawHref.startsWith('http') ? rawHref : origin + rawHref;
                if (seen.has(absUrl)) continue;
                seen.add(absUrl);
                let pathname = rawHref;
                try {
                    pathname = new URL(absUrl).pathname || rawHref;
                } catch (_e) {}
                const hasUserPrefix = /^\\/(?:[A-Za-z0-9._-]+)\\/(?:p|reel|tv)\\//.test(pathname);
                const img = a.querySelector('img');
                const imgAlt = img ? (img.getAttribute('alt') || '') : '';
                const textVal = (imgAlt || a.getAttribute('aria-label') || a.innerText || absUrl).trim().slice(0, 800);
                anchorRows.push({
                    source_url: absUrl,
                    author_handle: hasUserPrefix ? null : profileHandle,
                    text: textVal,
                });
                if (anchorRows.length >= limit) break;
            }
            return anchorRows;
        }
        """
        scroll_script = "() => { window.scrollTo(0, document.body ? document.body.scrollHeight : 0); return window.scrollY || 0; }"

        results: list[DiscoveredItem] = []
        seen_urls: set[str] = set()
        screens_read = 0
        cap = max(1, max_scrolls)

        async def _collect_all() -> tuple[list[DiscoveredItem], int]:
            nonlocal screens_read
            page = await self._ensure_page_inner()
            for step in range(cap):
                screens_read += 1
                raw_rows = await page.evaluate(script, max_items)
                added = 0
                for row in raw_rows or []:
                    if not isinstance(row, dict):
                        continue
                    src = str(row.get("source_url") or "").strip()
                    if not src or src in seen_urls:
                        continue
                    seen_urls.add(src)
                    raw_author = row.get("author_handle")
                    author_handle = (
                        _derive_handle(str(raw_author))
                        if isinstance(raw_author, str)
                        and raw_author.startswith(("http://", "https://", "/"))
                        else (str(raw_author).lstrip("@") if raw_author else _derive_handle(src))
                    )
                    results.append(
                        DiscoveredItem(
                            external_item_id=_derive_item_id(src),
                            content_type=ContentType.POST,
                            source_url=src,
                            text_content=str(row.get("text") or src),
                            author_handle=author_handle,
                            metadata={"extracted_via": "playwright"},
                        )
                    )
                    added += 1
                    if len(results) >= max_items:
                        return results[:max_items], screens_read
                if step > 0 and added == 0:
                    break
                if step + 1 < cap:
                    await page.evaluate(scroll_script)
                    if hasattr(page, "wait_for_timeout"):
                        await page.wait_for_timeout(600)
            return results[:max_items], screens_read

        try:
            items, screens_read = await self._on_pw_loop(_collect_all())
        except _BROWSER_SAFE_ERRORS:
            items = results[:max_items]

        self.last_screens_read = screens_read
        logger.info("feed_extract screens_read=%d items=%d", screens_read, len(items))
        return items

    async def _diagnose_empty_feed(self) -> tuple[str, str]:
        """Distinguish page load failure, login/challenge wall, genuinely empty, vs selector mismatch."""
        probe_script = """
        () => ({
            url: String(window.location.href || ''),
            text: String((document.body && document.body.innerText) || '').slice(0, 2000),
            has_password_input: Boolean(document.querySelector('input[type="password"]')),
        })
        """

        async def _do() -> Any:
            page = await self._ensure_page_inner()
            return await page.evaluate(probe_script)

        try:
            snap = await self._on_pw_loop(_do())
        except _BROWSER_SAFE_ERRORS as exc:
            msg = f"Page failed to load while reading feed ({type(exc).__name__})."
            logger.warning("empty_feed reason=page_load_failed detail=%s", msg)
            return "page_load_failed", msg

        if not isinstance(snap, dict):
            msg = "Page did not return readable DOM state."
            logger.warning("empty_feed reason=page_load_failed detail=%s", msg)
            return "page_load_failed", msg

        cur_url = str(snap.get("url") or self._url).lower()
        body_text = str(snap.get("text") or "").strip()
        body_lower = body_text.lower()
        has_pw = bool(snap.get("has_password_input"))

        wall_markers = (
            "/accounts/login",
            "/i/flow/login",
            "/login",
            "/challenge",
            "/checkpoint",
            "/two_factor",
        )
        if has_pw or any(m in cur_url for m in wall_markers):
            msg = (
                f"Login wall or challenge page encountered at "
                f"{sanitize_challenge_url(cur_url)}; reconnect required."
            )
            logger.warning(
                "empty_feed reason=challenge_or_login_wall url=%s",
                sanitize_challenge_url(cur_url),
            )
            raise SessionReconnectRequiredError(msg)

        empty_markers = (
            "no posts yet",
            "no tweets",
            "hasn't posted",
            "has not posted",
            "0 posts",
            "nothing here yet",
            "no results",
        )
        if any(marker in body_lower for marker in empty_markers):
            msg = "Profile loaded cleanly with no posts."
            logger.info("empty_feed reason=genuinely_no_posts url=%s", sanitize_challenge_url(cur_url))
            return "genuinely_no_posts", msg

        if not body_text:
            msg = "Page loaded with empty body content."
            logger.warning("empty_feed reason=page_load_failed url=%s", sanitize_challenge_url(cur_url))
            return "page_load_failed", msg

        msg = "Found 0 items, selectors may need updating."
        logger.warning(
            "empty_feed reason=selector_mismatch message=%s url=%s",
            msg,
            sanitize_challenge_url(cur_url),
        )
        return "selector_mismatch", msg

    async def extract_profile_items(
        self,
        *,
        username: str | None = None,
        profile_url: str | None = None,
        max_items: int = 10,
    ) -> list[DiscoveredItem]:
        self.last_empty_reason = None
        self.last_empty_message = None
        target_url = profile_url
        if not target_url and username:
            parsed = urlparse(self.url)
            origin = (
                f"{parsed.scheme}://{parsed.netloc}"
                if parsed.scheme and parsed.netloc
                else "https://x.com"
            )
            clean_handle = username.lstrip("@")
            prefix = "/user/" if "reddit.com" in origin else "/"
            target_url = f"{origin}{prefix}{clean_handle}"

        if target_url:
            try:
                await self.goto(target_url)
            except _BROWSER_SAFE_ERRORS as exc:
                self.last_empty_reason = "page_load_failed"
                self.last_empty_message = f"Page failed to load ({type(exc).__name__})."
                logger.warning(
                    "empty_feed reason=page_load_failed url=%s error=%s",
                    sanitize_challenge_url(target_url),
                    type(exc).__name__,
                )
                return []

        feed = await self.extract_feed_items(max_items=max_items)
        if feed:
            return feed

        reason, message = await self._diagnose_empty_feed()
        self.last_empty_reason = reason
        self.last_empty_message = message
        return []

    async def close(self) -> None:
        async def _do() -> None:
            if self._context is not None:
                with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                    await self._context.close()
                self._context = None
                self._page = None
            if self._pw is not None:
                with contextlib.suppress(*_BROWSER_SAFE_ERRORS):
                    await self._pw.stop()
                self._pw = None

        try:
            await self._on_pw_loop(_do())
        except RuntimeError:
            pass  # loop thread already stopped — context was already cleaned up on first close
        if self._loop_thread is not None:
            self._loop_thread.stop()

    def close_background(self) -> None:
        """Schedule async close safely from synchronous cleanup paths."""
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            loop.create_task(self.close())


def create_playwright_page_factory(
    *, headless: bool = True
) -> Callable[[Path], PlaywrightBrowserPage]:
    """Build a lazy per-profile Chromium page factory for SessionManager."""
    return lambda profile_dir: PlaywrightBrowserPage(
        profile_dir=profile_dir,
        headless=headless,
    )

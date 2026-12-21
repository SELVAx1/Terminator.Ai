"""Tests for PlaywrightBrowserPage adapter, persistent SessionManager, and live SDK advisory hooks."""

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from agents.shared.orchestration.llm_adapter import run_live_advisory
from backend.api.deps import get_session_manager
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.playwright_page import (
    PlaywrightBrowserPage,
    create_playwright_page_factory,
)
from backend.integrations.social_media.browser.selectors import TWITTER_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import AgentFramework, LoginOutcome, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider


class _FakeLocator:
    def __init__(self, page: "_FakeRawPlaywrightPage", selector: str) -> None:
        self._page = page
        self._selector = selector
        self.first = self

    async def count(self) -> int:
        if self._selector == '[data-terminator-nav-idx="1"]':
            return 1
        return 1 if self._selector in self._page.present_selectors else 0

    async def get_attribute(self, name: str) -> str | None:
        if name == "href" and self._selector == TWITTER_SELECTORS.authenticated_handle_selector:
            return "https://x.com/alex_pw"
        return None

    async def fill(self, value: str, timeout: int = 15_000) -> None:
        _ = timeout
        self._page.filled.append((self._selector, value))

    async def click(self, timeout: int = 15_000) -> None:
        _ = timeout
        self._page.clicked.append(self._selector)
        if self._selector == TWITTER_SELECTORS.submit_button:
            self._page.present_selectors = {TWITTER_SELECTORS.authenticated_indicator}
            self._page.url = TWITTER_SELECTORS.home_url
        elif self._selector == TWITTER_SELECTORS.menu_button:
            self._page.present_selectors.add(TWITTER_SELECTORS.delete_menu_item)
        elif self._selector == TWITTER_SELECTORS.delete_menu_item:
            self._page.present_selectors.add(TWITTER_SELECTORS.confirm_delete_button)
        elif self._selector == TWITTER_SELECTORS.confirm_delete_button:
            self._page.present_selectors.add(TWITTER_SELECTORS.deletion_confirmed_indicator)
        elif self._selector == '[data-terminator-nav-idx="1"]':
            if TWITTER_SELECTORS.confirm_delete_button in self._page.present_selectors:
                self._page.present_selectors.add(TWITTER_SELECTORS.deletion_confirmed_indicator)
                self._page.deleted_urls.add(self._page.url)
            elif TWITTER_SELECTORS.menu_button in self._page.present_selectors:
                self._page.present_selectors.add(TWITTER_SELECTORS.confirm_delete_button)

    async def wait_for(self, state: str = "visible", timeout: int = 8_000) -> None:
        _ = (state, timeout)
        if self._selector not in self._page.present_selectors:
            raise TimeoutError(f"Selector not visible: {self._selector}")


class _FakeRawPlaywrightPage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.present_selectors: set[str] = set()
        self.filled: list[tuple[str, str]] = []
        self.clicked: list[str] = []
        # Track deleted post URLs so goto() can show the tombstone on re-navigation.
        self.deleted_urls: set[str] = set()

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 25_000):
        _ = (wait_until, timeout)
        assert "generate_204" not in url, "Reachability probe must use context.request, not page.goto"
        self.url = url
        if url == TWITTER_SELECTORS.login_url:
            self.present_selectors = {
                TWITTER_SELECTORS.username_input,
                TWITTER_SELECTORS.password_input,
                TWITTER_SELECTORS.submit_button,
            }
        elif "/status/" in url and url in self.deleted_urls:
            # Post was deleted: show tombstone indicator so verify_deletion can confirm removal.
            self.present_selectors = {
                TWITTER_SELECTORS.authenticated_indicator,
                TWITTER_SELECTORS.deletion_confirmed_indicator,
            }
        elif "/status/" in url:
            self.present_selectors = {
                TWITTER_SELECTORS.authenticated_indicator,
                TWITTER_SELECTORS.feed_item_selector,
                TWITTER_SELECTORS.menu_button,
            }
        elif (
            url == TWITTER_SELECTORS.home_url
            and TWITTER_SELECTORS.authenticated_indicator not in self.present_selectors
        ):
            self.present_selectors = set(TWITTER_SELECTORS.logged_out_indicators)

    async def wait_for_timeout(self, ms: int) -> None:
        _ = ms

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def screenshot(self, mask=None) -> bytes:
        assert mask is not None
        return b"masked-png"

    async def evaluate(self, script: str, _limit: int | None = None):
        if "scrollTo" in script:
            return 0
        if "data-terminator-nav-idx" in script:
            if TWITTER_SELECTORS.confirm_delete_button in self.present_selectors:
                return {
                    "url": self.url,
                    "title": "Confirm",
                    "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
                    "elements": [
                        {
                            "role": "button",
                            "name": "Delete",
                            "clickable": True,
                            "in_dialog": True,
                            "selector": TWITTER_SELECTORS.confirm_delete_button,
                        }
                    ],
                    "login_wall": False,
                    "challenge": False,
                }
            return {
                "url": self.url,
                "title": "Post",
                "dialog": None,
                "elements": [
                    {
                        "role": "button",
                        "name": "More options",
                        "clickable": True,
                        "in_dialog": False,
                    }
                ],
                "login_wall": False,
                "challenge": False,
            }
        if "ready_state" in script:
            return {
                "final_url": self.url,
                "ready_state": "complete",
                "p_all": 0,
                "reel_all": 0,
                "tv_all": 0,
                "p_main": 0,
                "reel_main": 0,
                "tv_main": 0,
                "article_count": 1,
                "anchor_total": 1,
                "body_text_length": 40,
                "document_title": "alex_pw (@alex_pw)",
                "has_header": True,
                "has_profile_root": True,
                "login_wall_marker": False,
                "challenge_marker": False,
            }
        return [
            {
                "source_url": "https://x.com/alex_pw/status/888001",
                "text": "Playwright discovered post by @alex_pw",
            }
        ]


class _FakeContext:
    def __init__(
        self,
        page: _FakeRawPlaywrightPage,
        *,
        request_status: int = 204,
        request_exc: BaseException | None = None,
    ) -> None:
        self.pages = [page]
        self.closed = False
        self.cookies: list[dict] = []
        self.init_scripts: list[str] = []
        self.request_calls: list[tuple[str, int | None]] = []
        self._request_status = request_status
        self._request_exc = request_exc
        self.request = SimpleNamespace(get=self._request_get)

    async def _request_get(self, url: str, timeout: int | None = None):
        self.request_calls.append((url, timeout))
        if self._request_exc is not None:
            raise self._request_exc
        return SimpleNamespace(status=self._request_status)

    async def add_cookies(self, cookies: list[dict]) -> None:
        self.cookies.extend(cookies)
        if cookies and hasattr(self.pages[0], "present_selectors"):
            self.pages[0].present_selectors.add(TWITTER_SELECTORS.authenticated_indicator)
            self.pages[0].present_selectors.add(TWITTER_SELECTORS.authenticated_handle_selector)

    async def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    async def close(self) -> None:
        self.closed = True


class _FakePlaywrightRuntime:
    def __init__(self, page: _FakeRawPlaywrightPage) -> None:
        self._page = page
        self.stopped = False
        self.chromium = SimpleNamespace(launch_persistent_context=self._launch)
        self.ctx = _FakeContext(page)

    async def _launch(self, **_kwargs):
        return self.ctx

    async def stop(self) -> None:
        self.stopped = True


async def test_playwright_browser_page_full_connector_lifecycle():
    raw_page = _FakeRawPlaywrightPage()
    runtime = _FakePlaywrightRuntime(raw_page)

    async def _starter():
        return runtime

    repo = InMemoryRepository()
    user_id = uuid4()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    valid_state = json.dumps(
        {
            "cookies": [
                {"name": "auth_token", "value": "pw_auth", "domain": ".x.com"},
                {"name": "ct0", "value": "pw_ct0", "domain": ".x.com"},
            ],
            "origins": [],
        }
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(valid_state),
    )

    with tempfile.TemporaryDirectory() as tmp:
        mgr = SessionManager(
            repo=repo,
            profile_root=Path(tmp),
            page_factory=lambda pdir: PlaywrightBrowserPage(
                profile_dir=pdir, playwright_starter=_starter
            ),
        )
        async def _pw_nav_model(prompt: str) -> str:
            if "More options" in prompt:
                return json.dumps({"action": "click", "index": 1, "reason": "Open post menu"})
            if 'Dialog: "Delete post?"' in prompt:
                return json.dumps({"action": "request_commit", "index": 1, "reason": "Commit delete"})
            return json.dumps({"action": "stop", "reason": "No delete action"})

        connector = BrowserSessionConnector(
            selectors=TWITTER_SELECTORS,
            credential_provider=CredentialProvider(repo=repo, encryptor=encryptor),
            session_manager=mgr,
            pause_func=lambda _s: _noop(),
            navigation_model_caller=_pw_nav_model,
        )

        # Hydrate via PlaywrightBrowserPage + discover feed items
        items = await connector.discover_content(user_id=user_id)
        assert len(items) == 1
        assert len(runtime.ctx.cookies) == 2
        assert items[0].external_item_id == "888001"
        assert items[0].author_handle == "alex_pw"
        assert mgr._repo.get_browser_session(user_id, PlatformSlug.TWITTER).session_status == "active"
        # Discovery closes the page and releases the session & lock on completion
        assert mgr.get_active_page(user_id, PlatformSlug.TWITTER) is None
        assert runtime.ctx.closed is True

        # Masked screenshot succeeds ONLY when mask selectors provided
        pw_page = mgr.open_or_reuse_page(user_id, PlatformSlug.TWITTER)
        assert await pw_page.screenshot_masked([TWITTER_SELECTORS.password_input]) == b"masked-png"

        # 3-step UI deletion executes via Playwright locators
        del_res = await connector.delete_content(
            user_id=user_id,
            external_item_id="888001",
            source_url="https://x.com/alex_pw/status/888001",
        )
        assert del_res.success is True
        assert "confirmed" in del_res.status_note.lower()

        # Destroy session cleans up profile dir and closes context cleanly
        await pw_page.close()
        assert runtime.ctx.closed is True
        assert runtime.stopped is True
        mgr.destroy_session(user_id, PlatformSlug.TWITTER)
        assert not mgr.profile_path(user_id, PlatformSlug.TWITTER).exists()


def test_create_playwright_page_factory_lazy_instantiation():
    with tempfile.TemporaryDirectory() as tmp:
        factory = create_playwright_page_factory(headless=True)
        page = factory(Path(tmp) / "p1")
        assert isinstance(page, PlaywrightBrowserPage)
        assert page.url == "about:blank"


def test_deps_caches_session_manager_across_non_memory_repositories():
    class _SupabaseLikeRepo(InMemoryRepository):
        pass

    dev_settings = Settings(app_env="development")
    mgr1 = get_session_manager(settings=dev_settings, repo=_SupabaseLikeRepo())
    mgr2 = get_session_manager(settings=dev_settings, repo=_SupabaseLikeRepo())
    assert mgr1 is mgr2
    assert mgr1._page_factory is not None


async def test_live_sdk_advisory_adapters_and_fallback():
    class _FakeADKClient:
        async def generate(self, *, model, instruction, prompt):
            assert model == "gemini-2.5-pro"
            assert "summarize" in prompt.lower()
            return {"text": "ADK summary ok", "input_tokens": 110, "output_tokens": 42}

    class _FakeFoundryClient:
        async def complete(self, *, model, instruction, prompt):
            assert model == "gpt-4.1"
            return {"text": "Foundry summary ok", "input_tokens": 95, "output_tokens": 38}

    adk_res = await run_live_advisory(
        framework=AgentFramework.GOOGLE_ADK,
        model_name="gemini-2.5-pro",
        system_instruction="Orchestrator",
        prompt="Summarize removal",
        settings=Settings(app_env="development", google_api_key="AIzaFakeTestKey"),
        client_override=_FakeADKClient(),
    )
    assert adk_res.used_live_sdk is True
    assert adk_res.input_tokens == 110
    assert adk_res.output_tokens == 42

    foundry_res = await run_live_advisory(
        framework=AgentFramework.AZURE_FOUNDRY,
        model_name="gpt-4.1",
        system_instruction="Orchestrator",
        prompt="Summarize removal",
        settings=Settings(
            app_env="development",
            azure_foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/p1",
        ),
        client_override=_FakeFoundryClient(),
    )
    assert foundry_res.used_live_sdk is True
    assert foundry_res.input_tokens == 95
    assert foundry_res.output_tokens == 38

    genai_errors = pytest.importorskip("google.genai.errors")
    APIError = genai_errors.APIError

    class _FailingADKClient:
        async def generate(self, **_kwargs):
            raise APIError(code=429, response_json={"error": {"message": "quota"}})

    from agents.shared.orchestration.llm_adapter import LLMAdvisoryError

    with pytest.raises(LLMAdvisoryError):
        await run_live_advisory(
            framework=AgentFramework.GOOGLE_ADK,
            model_name="gemini-2.5-pro",
            system_instruction="Orchestrator",
            prompt="hi",
            settings=Settings(app_env="development", google_api_key="AIzaFakeTestKey"),
            client_override=_FailingADKClient(),
        )

    # Safe fallback in test mode without keys
    offline_res = await run_live_advisory(
        framework=AgentFramework.GOOGLE_ADK,
        model_name="gemini-2.5-pro",
        system_instruction="Orchestrator",
        prompt="Summarize removal",
        settings=Settings(app_env="test"),
    )
    assert offline_res.used_live_sdk is False
    assert offline_res.sdk_name == "deterministic"


def test_real_chromium_works_inside_windows_selector_event_loop():
    import asyncio
    import os

    prev_policy = asyncio.get_event_loop_policy()
    if os.name == "nt" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                page = PlaywrightBrowserPage(profile_dir=Path(tmp), headless=True)
                await page.goto(
                    "data:text/html,<article><a href=/insta/p/xyz987>p</a>Test</article>"
                )
                items = await page.extract_feed_items()
                await page.close()
                return items

        extracted = asyncio.run(_run())
        assert len(extracted) == 1
        assert extracted[0].external_item_id == "xyz987"
    finally:
        asyncio.set_event_loop_policy(prev_policy)


async def test_playwright_timeout_converts_cleanly_to_runtime_error():
    import pytest
    from playwright.async_api import TimeoutError as PwTimeoutError

    class _TimeoutLocator:
        def __init__(self) -> None:
            self.first = self

        async def wait_for(self, **_kwargs):
            raise PwTimeoutError("locator timed out")

        async def fill(self, *_args, **_kwargs):
            raise PwTimeoutError("fill timed out")

        async def click(self, **_kwargs):
            raise PwTimeoutError("click timed out")

        async def count(self) -> int:
            return 0

    class _TimeoutRawPage:
        url = "https://www.instagram.com/accounts/login/"

        def locator(self, _sel: str):
            return _TimeoutLocator()

    raw = _TimeoutRawPage()
    runtime = _FakePlaywrightRuntime(raw)  # type: ignore[arg-type]

    async def _starter():
        return runtime

    with tempfile.TemporaryDirectory() as tmp:
        pw_page = PlaywrightBrowserPage(profile_dir=Path(tmp), playwright_starter=_starter)
        await pw_page.dismiss_cookie_banners()
        with pytest.raises(RuntimeError, match="Browser input fill failed"):
            await pw_page.fill_input('input[name="password"]', "SuperSecretNeverLeaked!")
        with pytest.raises(RuntimeError, match="Browser click failed"):
            await pw_page.click('[data-testid="menu"]')


async def test_playwright_multi_selector_resolves_instagram_email_input():
    from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS

    class _EmailFormLocator:
        def __init__(self, parent: "_FakeRaw", visible_selector: str, target_sel: str) -> None:
            self._parent = parent
            self._visible = visible_selector
            self._target = target_sel
            self.first = self

        async def count(self) -> int:
            return 1 if self._target == self._visible else 0

        async def is_visible(self) -> bool:
            return self._target == self._visible

        async def wait_for(self, **_kwargs):
            return None

        async def fill(self, value: str, **_kwargs):
            self._parent.filled.append((self._target, value))

    class _FakeRaw:
        def __init__(self) -> None:
            self.url = INSTAGRAM_SELECTORS.login_url
            self.filled: list[tuple[str, str]] = []

        def locator(self, sel: str):
            return _EmailFormLocator(self, 'input[name="email"]', sel)

    raw = _FakeRaw()
    runtime = _FakePlaywrightRuntime(raw)  # type: ignore[arg-type]

    async def _starter():
        return runtime

    with tempfile.TemporaryDirectory() as tmp:
        pw_page = PlaywrightBrowserPage(profile_dir=Path(tmp), playwright_starter=_starter)
        assert await pw_page.has_selector('text="Sorry, your password was incorrect"') is False
        await pw_page.fill_input(INSTAGRAM_SELECTORS.username_input, "insta_user")
        assert raw.filled == [('input[name="email"]', "insta_user")]


async def test_instagram_challenge_url_and_bot_gate_halts_as_needs_user():
    from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS

    class _ChallengePage:
        def __init__(self) -> None:
            self.url = INSTAGRAM_SELECTORS.login_url
            self.filled: list[tuple[str, str]] = []
            self.solved = False

        async def hydrate_session(self, cookies: list[dict], origins: list[dict]) -> None:
            _ = (cookies, origins)

        async def goto(self, url: str) -> None:
            if url in (INSTAGRAM_SELECTORS.login_url, INSTAGRAM_SELECTORS.home_url) and not self.solved:
                self.url = "https://www.instagram.com/challenge/?next=/"
            else:
                self.url = url

        async def refresh_url(self) -> str:
            if self.solved:
                self.url = INSTAGRAM_SELECTORS.home_url
            return self.url

        async def has_selector(self, selector: str) -> bool:
            return bool(self.solved and selector == INSTAGRAM_SELECTORS.authenticated_indicator)

        async def fill_input(self, selector: str, value: str) -> None:
            self.filled.append((selector, value))

        async def click(self, _selector: str) -> None:
            return None

    repo = InMemoryRepository()
    user_id = uuid4()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    valid_ig_state = json.dumps(
        {
            "cookies": [
                {"name": "sessionid", "value": "ig_sess", "domain": ".instagram.com"},
                {"name": "csrftoken", "value": "ig_csrf", "domain": ".instagram.com"},
            ],
            "origins": [],
        }
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt(valid_ig_state),
    )
    challenge_page = _ChallengePage()
    with tempfile.TemporaryDirectory() as tmp:
        mgr = SessionManager(
            repo=repo,
            profile_root=Path(tmp),
            page_factory=lambda _dir: challenge_page,
        )
        conn = BrowserSessionConnector(
            selectors=INSTAGRAM_SELECTORS,
            credential_provider=CredentialProvider(repo=repo, encryptor=enc),
            session_manager=mgr,
            pause_func=lambda _s: _noop(),
        )
        _, auth = await conn.ensure_authenticated(user_id)
        assert auth.outcome == LoginOutcome.NEEDS_USER
        assert auth.reason == "bot_verification"
        assert challenge_page.filled == []  # Never tries to fill or bypass challenge

        # Once user completes visual check in browser window, classify_page_state refreshes URL
        challenge_page.solved = True
        res = await conn.classify_page_state(challenge_page)
        assert res.outcome == LoginOutcome.LOGGED_IN
        mgr.release_all_locks()


async def _noop() -> None:
    return None


async def test_playwright_chrome_channel_with_chromium_fallback_warning(caplog):
    import logging

    caplog.set_level(logging.INFO)
    raw = _FakeRawPlaywrightPage()
    launch_calls: list[dict] = []

    async def _launch_with_fallback(**kwargs):
        launch_calls.append(dict(kwargs))
        if kwargs.get("channel") == "chrome":
            raise RuntimeError("Chrome executable not installed")
        fake_ctx = _FakeContext(raw, request_status=204)
        return fake_ctx

    runtime = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=_launch_with_fallback),
        stop=_noop,
    )

    async def _starter():
        return runtime

    with tempfile.TemporaryDirectory() as tmp:
        pw_page = PlaywrightBrowserPage(
            profile_dir=Path(tmp) / "p_chrome_fallback",
            headless=False,
            playwright_starter=_starter,
        )
        ok = await pw_page.check_reachability("https://www.google.com/generate_204")
        assert ok is True
        assert pw_page._page is None  # No probe page created
        assert raw.url == "about:blank"  # page.goto never called
        assert pw_page._context.request_calls == [("https://www.google.com/generate_204", 15_000)]
        assert pw_page.browser_channel == "chromium"
        assert pw_page.last_reachability_status == 204
        assert launch_calls[0].get("channel") == "chrome"
        assert "channel" not in launch_calls[1]
        assert "falling back to bundled Chromium" in caplog.text
        assert "target_url=https://www.google.com/generate_204" in caplog.text
        assert "timeout_ms=15000" in caplog.text
        assert "outcome=reachable" in caplog.text
        assert "status=204" in caplog.text
        assert "elapsed_ms=" in caplog.text


async def test_playwright_reachability_probe_non_204_returns_false_with_status_logged(caplog):
    import logging

    caplog.set_level(logging.INFO)
    raw = _FakeRawPlaywrightPage()
    fake_ctx = _FakeContext(raw, request_status=503)

    async def _launch(**_kwargs):
        return fake_ctx

    runtime = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=_launch),
        stop=_noop,
    )

    async def _starter():
        return runtime

    with tempfile.TemporaryDirectory() as tmp:
        pw_page = PlaywrightBrowserPage(
            profile_dir=Path(tmp) / "p_non_204",
            headless=False,
            playwright_starter=_starter,
        )
        ok = await pw_page.check_reachability("https://www.google.com/generate_204")
        assert ok is False
        assert pw_page._page is None
        assert fake_ctx.request_calls == [("https://www.google.com/generate_204", 15_000)]
        assert pw_page.last_reachability_status == 503
        assert "status=503" in caplog.text
        assert "outcome=unreachable" in caplog.text
        assert "timeout_ms=15000" in caplog.text
        assert "elapsed_ms=" in caplog.text


async def test_playwright_reachability_probe_logs_exception_and_returns_false(caplog):
    import logging

    caplog.set_level(logging.INFO)
    raw = _FakeRawPlaywrightPage()
    fake_ctx = _FakeContext(raw, request_exc=RuntimeError("net::ERR_INTERNET_DISCONNECTED"))

    async def _launch(**_kwargs):
        return fake_ctx

    runtime = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=_launch),
        stop=_noop,
    )

    async def _starter():
        return runtime

    with tempfile.TemporaryDirectory() as tmp:
        pw_page = PlaywrightBrowserPage(
            profile_dir=Path(tmp) / "p_offline",
            headless=False,
            playwright_starter=_starter,
        )
        ok = await pw_page.check_reachability("https://www.google.com/generate_204")
        assert ok is False
        assert pw_page._page is None
        assert fake_ctx.request_calls == [("https://www.google.com/generate_204", 15_000)]
        assert pw_page.last_reachability_error == "RuntimeError: net::ERR_INTERNET_DISCONNECTED"
        assert "timeout_ms=15000" in caplog.text
        assert "outcome=unreachable" in caplog.text
        assert "error=RuntimeError: net::ERR_INTERNET_DISCONNECTED" in caplog.text
        assert "elapsed_ms=" in caplog.text


async def test_lock_file_cleared_after_failed_deletion():
    """Profile lock file is released on every delete_content failure path.

    Before the try/finally fix, delete_content leaked the lock on failure exits.
    On Windows that caused a PermissionError when TemporaryDirectory tried to clean up.
    """
    raw_page = _FakeRawPlaywrightPage()
    runtime = _FakePlaywrightRuntime(raw_page)

    async def _starter():
        return runtime

    repo = InMemoryRepository()
    user_id = uuid4()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    valid_state = json.dumps(
        {
            "cookies": [
                {"name": "auth_token", "value": "pw_auth", "domain": ".x.com"},
                {"name": "ct0", "value": "pw_ct0", "domain": ".x.com"},
            ],
            "origins": [],
        }
    )
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(valid_state),
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        mgr = SessionManager(
            repo=repo,
            profile_root=tmp_path,
            page_factory=lambda pdir: PlaywrightBrowserPage(
                profile_dir=pdir, playwright_starter=_starter
            ),
        )

        # Agent always scrolls → hits step_limit → delete_content returns UNKNOWN
        async def _scroll_forever(prompt: str) -> str:
            return json.dumps({"action": "scroll", "direction": "down", "reason": "loop"})

        connector = BrowserSessionConnector(
            selectors=TWITTER_SELECTORS,
            credential_provider=CredentialProvider(repo=repo, encryptor=encryptor),
            session_manager=mgr,
            pause_func=lambda _s: _noop(),
            navigation_model_caller=_scroll_forever,
        )

        result = await connector.delete_content(
            user_id=user_id,
            external_item_id="888001",
            source_url="https://x.com/alex_pw/status/888001",
        )
        assert result.success is False
        assert result.error_code == "deletion_unverified"

        # Lock file must be gone — otherwise TemporaryDirectory cleanup raises PermissionError on Windows.
        profile_dir = mgr.profile_path(user_id, PlatformSlug.TWITTER)
        lock_file = profile_dir / ".terminator.lock"
        assert not lock_file.exists(), f"Lock file still held after failed deletion: {lock_file}"
        # No active page should remain registered in the session manager.
        assert mgr.get_active_page(user_id, PlatformSlug.TWITTER) is None


def test_observe_dom_every_element_has_non_empty_selector_that_resolves():
    """Every element, including dialog buttons, gets a [data-terminator-nav-idx="N"] selector that resolves.

    Before the Item-1 fix the capped.forEach loop only stamped the DOM attribute but never
    set entry.selector, so _normalize_elements always produced ObservedElement.selector == "".
    After the fix, entry.selector is set to '[data-terminator-nav-idx="N"]' in the same loop.
    """
    import asyncio
    import os

    prev_policy = asyncio.get_event_loop_policy()
    if os.name == "nt" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                page = PlaywrightBrowserPage(profile_dir=Path(tmp), headless=True)
                try:
                    await page.goto(
                        "data:text/html,"
                        "<button>Like</button>"
                        '<dialog open role="dialog">'
                        "<h2>Delete post?</h2>"
                        "<button>Confirm</button>"
                        "<button>Cancel</button>"
                        "</dialog>"
                    )
                    snap = await page.observe_dom()
                    elements = snap.get("elements", [])
                    resolved: list[tuple[str, str, bool]] = []
                    for el in elements:
                        sel = el.get("selector", "")
                        found = await page.has_selector(sel) if sel else False
                        resolved.append((el.get("name", "?"), sel, found))
                    return elements, resolved
                finally:
                    await page.close()

        elements, resolved = asyncio.run(_run())
    finally:
        asyncio.set_event_loop_policy(prev_policy)

    assert len(elements) >= 3, f"Expected ≥3 elements (Like, Confirm, Cancel), got {len(elements)}"
    for name, sel, found in resolved:
        assert sel, f"element {name!r} has empty selector"
        assert sel.startswith('[data-terminator-nav-idx="'), f"unexpected selector for {name!r}: {sel!r}"
        assert found, f"selector {sel!r} for {name!r} did not resolve in the DOM"


async def test_live_sdk_advisory_429_retries_with_delay_and_succeeds():
    """429 with RetryInfo is retried after the specified delay; second call succeeds.

    The fake client raises APIError(429) on the first call with retryDelay="5s" in the
    error details, then returns a successful result.  The retry mechanism reads the delay,
    sleeps for (5 + margin) seconds, and returns the successful result.
    """
    import unittest.mock

    genai_errors = pytest.importorskip("google.genai.errors")
    APIError = genai_errors.APIError

    sleep_calls: list[float] = []
    call_count = 0

    class _Flaky429Client:
        async def generate(self, **_kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise APIError(
                    code=429,
                    response_json={
                        "error": {
                            "message": "quota exceeded",
                            "details": [
                                {
                                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                                    "retryDelay": "5s",
                                }
                            ],
                        }
                    },
                )
            return {"text": "retry succeeded", "input_tokens": 50, "output_tokens": 10}

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    with unittest.mock.patch("asyncio.sleep", side_effect=_fake_sleep):
        result = await run_live_advisory(
            framework=AgentFramework.GOOGLE_ADK,
            model_name="gemini-2.5-pro",
            system_instruction="Orchestrator",
            prompt="hi",
            settings=Settings(app_env="development", google_api_key="AIzaFakeTestKey"),
            client_override=_Flaky429Client(),
        )

    assert result.used_live_sdk is True
    assert result.text == "retry succeeded"
    assert call_count == 2, f"Expected 2 SDK calls (1 fail + 1 success), got {call_count}"
    assert len(sleep_calls) == 1, "Expected exactly one sleep for the 429 backoff"
    # Delay = retryDelay (5s) + margin (1s)
    assert sleep_calls[0] >= 5.0, f"Sleep delay should be ≥5s (RetryInfo + margin) but got {sleep_calls[0]}"


async def test_playwright_close_is_idempotent():
    """Calling close() twice must not raise and must release the lock file both times.

    Before the fix, the second close() raised RuntimeError because _on_pw_loop tried to
    schedule work on the already-stopped loop thread.  After the fix, the RuntimeError is
    suppressed and both close() calls succeed silently.
    """
    raw_page = _FakeRawPlaywrightPage()
    runtime = _FakePlaywrightRuntime(raw_page)

    async def _starter():
        return runtime

    with tempfile.TemporaryDirectory() as tmp:
        profile_dir = Path(tmp) / "close_idempotent"
        pw_page = PlaywrightBrowserPage(profile_dir=profile_dir, playwright_starter=_starter)

        # First close — should succeed and clean up context.
        await pw_page.close()
        assert pw_page._context is None
        assert pw_page._pw is None

        # Second close — must not raise.
        await pw_page.close()  # RuntimeError was raised here before the fix


def test_observe_dom_stamp_count_equals_cap():
    """The number of stamped elements returned by observe_dom() equals the cap argument.

    Before this fix, the JS always sliced to a hardcoded 120 regardless of what
    DEFAULT_MAX_ELEMENTS was set to.  After the fix, max_elements is passed into the
    script as an argument so the two caps are always identical.

    The test builds a page with more than the chosen cap, calls observe_dom(max_elements=N),
    and verifies that exactly N elements come back — no more, no fewer — and that
    _normalize_elements applied to that snapshot also returns exactly N ObservedElements.
    """
    import asyncio
    import os

    from agents.shared.orchestration.navigation_agent import _normalize_elements

    CAP = 7  # small cap easy to reason about; page has 20 buttons

    prev_policy = asyncio.get_event_loop_policy()
    if os.name == "nt" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:

        async def _run():
            buttons_html = "".join(f"<button>Btn{i}</button>" for i in range(20))
            with tempfile.TemporaryDirectory() as tmp:
                page = PlaywrightBrowserPage(profile_dir=Path(tmp), headless=True)
                try:
                    await page.goto(f"data:text/html,{buttons_html}")
                    return await page.observe_dom(max_elements=CAP)
                finally:
                    await page.close()

        snap = asyncio.run(_run())
    finally:
        asyncio.set_event_loop_policy(prev_policy)

    elements = snap.get("elements", [])
    assert len(elements) == CAP, (
        f"JS cap should stamp exactly {CAP} elements but got {len(elements)}"
    )
    # Python normalisation must also respect the same cap.
    normalized = _normalize_elements(elements, has_dialog=False, max_elements=CAP)
    assert len(normalized) == CAP, (
        f"_normalize_elements should return exactly {CAP} elements but got {len(normalized)}"
    )
    # Every element has a valid selector.
    for el in elements:
        assert el.get("selector"), f"element {el.get('name')!r} has empty selector"

"""Unified BrowserSessionConnector replacing OAuth connectors across all platforms."""

import asyncio
import contextlib
import inspect
import logging
import weakref
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import httpx

from agents.shared.orchestration.deletion_agent import (
    run_deletion,
    verify_deletion,
)
from agents.shared.orchestration.navigation_agent import (
    DEFAULT_MAX_STEPS,
    ModelCaller,
)
from backend.integrations.base_connector import CapabilitySupport, ConnectorCapabilities
from backend.integrations.social_media.base import (
    DeletionAttemptResult,
    DiscoveredItem,
    SocialConnector,
    VerificationProbeResult,
)
from backend.integrations.social_media.browser.selectors.base import PlatformSelectorConfig
from backend.integrations.social_media.browser.session_manager import (
    ProfileLockError,
    SessionBlockedError,
    SessionBudgetExceededError,
    SessionManager,
    SessionReconnectRequiredError,
)
from backend.schemas.domain import (
    LoginOutcome,
    LoginResult,
    PlatformSlug,
    VerificationOutcome,
)
from backend.security.sanitization import sanitize_challenge_url
from backend.security.vault import (
    CredentialProvider,
    VaultNotFoundError,
    has_valid_session_cookie,
    is_platform_connected,
)
from backend.services.classification_service import canonicalize_handle

logger = logging.getLogger(__name__)

_NON_PROFILE_PATH_PREFIXES: tuple[str, ...] = (
    "/home",
    "/explore",
    "/reels",
    "/discover",
    "/for-you",
    "/r/popular",
    "/r/all",
    "/i/",
    "/accounts/",
    "/direct/",
)


def _is_feed_or_explore_url(url: str) -> bool:
    """Return True if url points to a home feed, explore page, or non-profile root."""
    if not url:
        return True
    parsed = urlparse(url.strip())
    path = (parsed.path or "").lower()
    if path in ("", "/"):
        return True
    return any(path == p.rstrip("/") or path.startswith(p) for p in _NON_PROFILE_PATH_PREFIXES)


def _extract_cookie_value(
    cookies: list[dict[str, Any]],
    *,
    name: str,
    domain_suffix: str,
) -> str | None:
    target_name = name.lower()
    target_domain = domain_suffix.lower().lstrip(".")
    for c in cookies:
        if not isinstance(c, dict):
            continue
        c_name = str(c.get("name", "")).strip().lower()
        if c_name != target_name:
            continue
        c_domain = str(c.get("domain", "")).strip().lower().lstrip(".")
        if c_domain == target_domain or c_domain.endswith(f".{target_domain}"):
            val = str(c.get("value", "")).strip()
            if val:
                return val
    return None


class BrowserChallengeError(RuntimeError):
    """Raised when a session hits NEEDS_USER or BLOCKED_BY_PLATFORM (never retried)."""

    def __init__(
        self,
        outcome: LoginOutcome,
        reason: str,
        url: str | None = None,
    ) -> None:
        self.outcome = outcome
        self.reason = reason
        self.url = url
        super().__init__(f"{outcome.value}: {reason}")


class BrowserSessionConnector(SocialConnector):
    """Unified authenticated browser-session connector driven by declarative selectors."""

    def __init__(
        self,
        *,
        selectors: PlatformSelectorConfig,
        credential_provider: CredentialProvider,
        session_manager: SessionManager,
        public_transport: httpx.AsyncBaseTransport | None = None,
        pause_func: Callable[[float], Awaitable[None]] | None = None,
        rate_limiter: Any | None = None,
        navigation_model_caller: ModelCaller | None = None,
        navigation_max_steps: int = DEFAULT_MAX_STEPS,
    ) -> None:
        self.selectors = selectors
        self.platform_slug = selectors.platform_slug
        self.slug = selectors.platform_slug.value
        self.priority_order = selectors.priority_order
        self._creds = credential_provider
        self._sessions = session_manager
        self._public_transport = public_transport
        self._pause = pause_func or asyncio.sleep
        self._rate_limiter = rate_limiter
        self._nav_model_caller = navigation_model_caller
        self._nav_max_steps = navigation_max_steps
        self._session_handles: dict[tuple[UUID, str], tuple[Any, str | None]] = {}
        self._logged_missing_handle: set[tuple[UUID, str]] = set()

    def get_capabilities(self) -> ConnectorCapabilities:
        return ConnectorCapabilities(
            slug=self.slug,
            display_name=self.selectors.display_name,
            priority_order=self.priority_order,
            access_mode="browser_session",
            required_scopes=[],
            deletion_scopes=[],
            operations={
                "profile_lookup": CapabilitySupport.SUPPORTED_API,
                "own_post_discovery": CapabilitySupport.SUPPORTED_API,
                "own_post_deletion": CapabilitySupport.SUPPORTED_API,
                "account_deletion": CapabilitySupport.GUIDED_USER_ACTION,
            },
            notes=(
                "Uses imported browser session state via CredentialProvider (no passwords, no OAuth), "
                "3-step confirmed UI deletion, fixed rate-limit spacing, 40-action session cap, "
                "and dual-view verification."
            ),
        )

    async def _is_logged_in(self, page: Any) -> bool:
        """Verify authenticated DOM indicator and reject any logged-out page."""
        return bool(await page.has_selector(self.selectors.authenticated_indicator))

    async def _is_logged_out(self, page: Any) -> bool:
        for sel in self.selectors.logged_out_indicators:
            if await page.has_selector(sel):
                return True
        cur_url = str(getattr(page, "url", "")).lower()
        return any(m in cur_url for m in self.selectors.login_wall_url_markers)

    async def classify_page_state(self, page: Any) -> LoginResult:
        """Classify current page strictly into LOGGED_IN, NEEDS_USER, BLOCKED_BY_PLATFORM, or FAILED."""
        if hasattr(page, "refresh_url"):
            await page.refresh_url()
        cur_url = sanitize_challenge_url(str(getattr(page, "url", "")))

        for marker in self.selectors.block_indicators:
            if await page.has_selector(marker):
                return LoginResult(
                    outcome=LoginOutcome.BLOCKED_BY_PLATFORM,
                    reason="Action blocked or rate limited by platform.",
                    url=cur_url,
                )

        for sel, reason in self.selectors.challenge_indicators.items():
            if await page.has_selector(sel):
                return LoginResult(
                    outcome=LoginOutcome.NEEDS_USER,
                    reason=reason,
                    url=cur_url,
                )

        for bad_sel in self.selectors.bad_credential_indicators:
            if await page.has_selector(bad_sel):
                return LoginResult(
                    outcome=LoginOutcome.FAILED,
                    reason="Invalid platform username or password.",
                    url=cur_url,
                )

        cur_url_lower = cur_url.lower()
        for url_marker in self.selectors.challenge_url_markers:
            if url_marker in cur_url_lower:
                reason = "checkpoint"
                if "two_factor" in url_marker:
                    reason = "totp"
                elif "challenge" in url_marker:
                    reason = "bot_verification"
                return LoginResult(
                    outcome=LoginOutcome.NEEDS_USER,
                    reason=reason,
                    url=cur_url,
                )

        if await self._is_logged_in(page):
            return LoginResult(outcome=LoginOutcome.LOGGED_IN, url=cur_url)

        return LoginResult(
            outcome=LoginOutcome.FAILED,
            reason="Login did not reach authenticated state.",
            url=cur_url,
        )

    async def ensure_authenticated(self, user_id: UUID) -> tuple[Any, LoginResult]:
        """Authenticate strictly from stored Vault session (persistent profile or storageState); never prompt login."""
        try:
            self._sessions.assert_not_blocked(user_id, self.platform_slug)
        except SessionBlockedError as exc:
            logger.info(
                "ensure_authenticated platform=%s profile_path=none session_cookie_found=false outcome=BLOCKED_BY_PLATFORM reason=%s",
                self.platform_slug.value,
                exc,
            )
            return None, LoginResult(
                outcome=LoginOutcome.BLOCKED_BY_PLATFORM,
                reason=str(exc),
                url=None,
            )

        if not is_platform_connected(
            self._creds._repo,
            user_id,
            self.platform_slug,
            encryptor=self._creds._encryptor,
        ):
            self._sessions.wipe_expired_sessions(user_id, self.platform_slug)
            reason = (
                f"No active {self.selectors.display_name} session in Vault. "
                f"Please reconnect {self.selectors.display_name} in the Platform Session Vault."
            )
            logger.info(
                "ensure_authenticated platform=%s profile_path=none session_cookie_found=false outcome=FAILED reason=%s",
                self.platform_slug.value,
                "vault_session_missing",
            )
            return None, LoginResult(outcome=LoginOutcome.FAILED, reason=reason)

        # Resolve stored session from credential_vault BEFORE touching browser context
        try:
            handle = self._creds.resolve_session_state(user_id, self.platform_slug)
        except (VaultNotFoundError, ValueError) as exc:
            logger.info(
                "ensure_authenticated platform=%s profile_path=none session_cookie_found=false outcome=FAILED reason=%s",
                self.platform_slug.value,
                exc,
            )
            return None, LoginResult(
                outcome=LoginOutcome.FAILED,
                reason=(
                    f"{exc} Please reconnect {self.selectors.display_name} "
                    "in the Platform Session Vault."
                ),
            )

        if handle.mode == "persistent_profile" and not handle.profile_path:
            reason = (
                f"Persistent profile path missing for {self.selectors.display_name}. "
                f"Please reconnect {self.selectors.display_name} in the Platform Session Vault."
            )
            logger.info(
                "ensure_authenticated platform=%s profile_path=missing session_cookie_found=false outcome=FAILED reason=%s",
                self.platform_slug.value,
                "persistent_profile_path_missing",
            )
            return None, LoginResult(outcome=LoginOutcome.FAILED, reason=reason)

        target_profile_dir: Path | None = (
            Path(handle.profile_path)
            if handle.mode == "persistent_profile" and handle.profile_path
            else None
        )
        profile_label = str(target_profile_dir or "ephemeral_storage_state")

        try:
            if target_profile_dir is not None:
                # Launch or reuse this exact persistent profile directory (never create a fresh context)
                page = self._sessions.open_or_reuse_page(
                    user_id,
                    self.platform_slug,
                    profile_dir=target_profile_dir,
                )
            else:
                existing_page = self._sessions.get_active_page(user_id, self.platform_slug)
                if existing_page is not None:
                    page = existing_page
                else:
                    page = self._sessions.open_or_reuse_page(user_id, self.platform_slug)
                    await self._creds.hydrate_context(handle, page)
            await page.goto(self.selectors.home_url)
        except (ProfileLockError, RuntimeError, TimeoutError, OSError) as exc:
            err_reason = f"Session launch failed ({str(exc) or type(exc).__name__})."
            logger.info(
                "ensure_authenticated platform=%s profile_path=%s session_cookie_found=false outcome=FAILED reason=%s",
                self.platform_slug.value,
                profile_label,
                err_reason,
            )
            return None, LoginResult(outcome=LoginOutcome.FAILED, reason=err_reason)

        cur_url = sanitize_challenge_url(str(getattr(page, "url", self.selectors.home_url)))
        page_state = await self.classify_page_state(page)
        if page_state.outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
            self._sessions.mark_blocked(
                user_id,
                self.platform_slug,
                reason=page_state.reason or "blocked",
                block_type="platform_block",
            )
            logger.info(
                "ensure_authenticated platform=%s profile_path=%s session_cookie_found=unknown outcome=BLOCKED_BY_PLATFORM reason=%s",
                self.platform_slug.value,
                profile_label,
                page_state.reason or "blocked",
            )
            return page, page_state
        if page_state.outcome == LoginOutcome.NEEDS_USER:
            self._sessions.mark_needs_user(
                user_id,
                self.platform_slug,
                reason=page_state.reason or "challenge",
                url=page_state.url or self.selectors.home_url,
            )
            logger.info(
                "ensure_authenticated platform=%s profile_path=%s session_cookie_found=unknown outcome=NEEDS_USER reason=%s",
                self.platform_slug.value,
                profile_label,
                page_state.reason or "challenge",
            )
            return page, page_state

        # Primary authentication decision: inspect context session cookies directly
        cookies: list[dict[str, Any]] = []
        has_cookie_api = False
        if hasattr(page, "get_context_cookies"):
            cookies = await page.get_context_cookies()
            has_cookie_api = True
        elif getattr(page, "hydrated_cookies", None):
            cookies = list(getattr(page, "hydrated_cookies", []))
            has_cookie_api = True

        if has_cookie_api:
            cookie_found, cookie_reason = has_valid_session_cookie(
                self.platform_slug, cookies
            )
            if not cookie_found:
                self._sessions.close_live_page(user_id, self.platform_slug)
                fail_msg = (
                    f"reconnect_required ({cookie_reason}): {self.selectors.display_name} session is "
                    f"not authenticated. Please reconnect {self.selectors.display_name} in the Platform Session Vault."
                )
                logger.info(
                    "ensure_authenticated platform=%s profile_path=%s session_cookie_found=false outcome=FAILED reason=%s",
                    self.platform_slug.value,
                    profile_label,
                    f"reconnect_required:{cookie_reason}",
                )
                return None, LoginResult(
                    outcome=LoginOutcome.FAILED,
                    reason=fail_msg,
                    url=cur_url,
                )

            # Secondary confirmation: reject only if the platform explicitly redirected to a login wall
            if await self._is_logged_out(page):
                self._sessions.close_live_page(user_id, self.platform_slug)
                fail_msg = (
                    f"reconnect_required (logged_out_page): {self.selectors.display_name} redirected "
                    f"to a login page despite stored cookie. Please reconnect {self.selectors.display_name} "
                    "in the Platform Session Vault."
                )
                logger.info(
                    "ensure_authenticated platform=%s profile_path=%s session_cookie_found=true outcome=FAILED reason=%s",
                    self.platform_slug.value,
                    profile_label,
                    "reconnect_required:logged_out_page_redirect",
                )
                return None, LoginResult(
                    outcome=LoginOutcome.FAILED,
                    reason=fail_msg,
                    url=cur_url,
                )

            self._sessions.mark_active(
                user_id,
                self.platform_slug,
                expires_at=handle.expires_at,
                profile_dir_name=handle.profile_path,
            )
            logger.info(
                "ensure_authenticated platform=%s profile_path=%s session_cookie_found=true outcome=LOGGED_IN reason=%s",
                self.platform_slug.value,
                profile_label,
                cookie_reason,
            )
            return page, LoginResult(
                outcome=LoginOutcome.LOGGED_IN,
                reason=cookie_reason,
                url=cur_url,
            )

        # Fallback only for unit-test mock pages lacking cookie APIs
        if page_state.outcome == LoginOutcome.LOGGED_IN:
            self._sessions.mark_active(
                user_id,
                self.platform_slug,
                expires_at=handle.expires_at,
                profile_dir_name=handle.profile_path,
            )
            logger.info(
                "ensure_authenticated platform=%s profile_path=%s session_cookie_found=true outcome=LOGGED_IN reason=%s",
                self.platform_slug.value,
                profile_label,
                "mock_page_authenticated",
            )
            return page, LoginResult(
                outcome=LoginOutcome.LOGGED_IN,
                reason="mock_page_authenticated",
                url=cur_url,
            )

        self._sessions.close_live_page(user_id, self.platform_slug)
        fail_reason = (
            f"reconnect_required: {self.selectors.display_name} session could not be verified. "
            f"Please reconnect {self.selectors.display_name} in the Platform Session Vault."
        )
        logger.info(
            "ensure_authenticated platform=%s profile_path=%s session_cookie_found=false outcome=FAILED reason=%s",
            self.platform_slug.value,
            profile_label,
            f"reconnect_required:{page_state.reason or 'session_unauthenticated'}",
        )
        return None, LoginResult(
            outcome=LoginOutcome.FAILED,
            reason=fail_reason,
            url=cur_url,
        )

    async def search_profile(
        self,
        *,
        username: str | None = None,
        profile_url: str | None = None,
        user_id: UUID | None = None,
    ) -> list[DiscoveredItem]:
        if user_id is None:
            return []
        page, auth = await self.ensure_authenticated(user_id)
        if auth.outcome == LoginOutcome.NEEDS_USER:
            raise BrowserChallengeError(auth.outcome, auth.reason or "challenge", auth.url)
        if auth.outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
            raise BrowserChallengeError(auth.outcome, auth.reason or "blocked", auth.url)
        if auth.outcome != LoginOutcome.LOGGED_IN:
            raise BrowserChallengeError(
                LoginOutcome.FAILED,
                auth.reason or "Authentication failed.",
                auth.url,
            )

        if hasattr(page, "extract_profile_items"):
            return await page.extract_profile_items(username=username, profile_url=profile_url)
        return []

    def _build_own_profile_url(self, handle: str) -> str:
        clean = handle.lstrip("@").strip("/")
        if self.platform_slug == PlatformSlug.FACEBOOK and clean.startswith("id="):
            fb_id = clean[3:]
            return f"https://www.facebook.com/profile.php?id={fb_id}"
        if self.selectors.profile_url_template:
            return self.selectors.profile_url_template.format(handle=clean)
        home = self.selectors.home_url.rstrip("/")
        return f"{home}/{clean}"

    def _url_matches_profile(self, url: str, handle: str) -> bool:
        return canonicalize_handle(url, self.platform_slug) == handle

    async def _resolve_handle_from_cookies(self, page: Any) -> str | None:
        if self.platform_slug != PlatformSlug.INSTAGRAM:
            return None
        if not hasattr(page, "lookup_handle_by_user_id"):
            return None
        cookies: list[dict[str, Any]] = []
        if hasattr(page, "get_context_cookies"):
            try:
                cookies = await page.get_context_cookies()
            except (RuntimeError, TimeoutError, ValueError, OSError):
                cookies = []
        elif getattr(page, "hydrated_cookies", None):
            cookies = list(getattr(page, "hydrated_cookies", []))
        ds_user_id = _extract_cookie_value(
            cookies,
            name="ds_user_id",
            domain_suffix="instagram.com",
        )
        if not ds_user_id:
            return None
        try:
            return await page.lookup_handle_by_user_id("instagram", ds_user_id)
        except (RuntimeError, TimeoutError, ValueError, OSError, TypeError):
            return None

    async def _resolve_authenticated_handle(self, user_id: UUID, page: Any) -> str | None:
        """Read and cache the logged-in account handle once per active session."""
        key = (user_id, self.slug)
        cached = self._session_handles.get(key)
        if cached is not None:
            cached_ref, cached_handle = cached
            if cached_ref is not None and cached_ref() is page:
                return cached_handle

        source = "unknown"
        handle: str | None = None

        if hasattr(page, "get_authenticated_handle"):
            fn = page.get_authenticated_handle
            try:
                sig = inspect.signature(fn)
                if len(sig.parameters) >= 1:
                    raw_handle = await fn(self.selectors.authenticated_handle_selector)
                else:
                    raw_handle = await fn()
            except (RuntimeError, TimeoutError, ValueError, OSError, TypeError):
                raw_handle = None
            handle = canonicalize_handle(raw_handle, self.platform_slug)
            if handle is not None:
                source = "nav_profile_link"

        if handle is None:
            raw_cookie_handle = await self._resolve_handle_from_cookies(page)
            handle = canonicalize_handle(raw_cookie_handle, self.platform_slug)
            if handle is not None:
                source = "cookie_ds_user_id"
        if handle is not None:
            logger.info(
                "Resolved authenticated handle platform=%s user_id=%s handle=%s source=%s",
                self.slug,
                user_id,
                handle,
                source,
            )
        elif key not in self._logged_missing_handle:
            self._logged_missing_handle.add(key)
            logger.warning(
                "Could not resolve authenticated handle for platform=%s user_id=%s; "
                "failing closed with zero discovery.",
                self.slug,
                user_id,
            )

        try:
            page_ref: Any = weakref.ref(page)
        except TypeError:
            page_ref = None
        if page_ref is not None:
            self._session_handles[key] = (page_ref, handle)
        return handle

    async def discover_content(
        self,
        *,
        user_id: UUID,
        max_items: int = 50,
    ) -> list[DiscoveredItem]:
        page, auth = await self.ensure_authenticated(user_id)
        keep_open_for_challenge = False
        try:
            if auth.outcome == LoginOutcome.NEEDS_USER:
                keep_open_for_challenge = True
                raise BrowserChallengeError(auth.outcome, auth.reason or "challenge", auth.url)
            if auth.outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
                raise BrowserChallengeError(auth.outcome, auth.reason or "blocked", auth.url)
            if auth.outcome != LoginOutcome.LOGGED_IN:
                raise BrowserChallengeError(
                    LoginOutcome.FAILED,
                    auth.reason or "Authentication failed.",
                    auth.url,
                )

            logged_in_handle = await self._resolve_authenticated_handle(user_id, page)
            if not logged_in_handle:
                raise BrowserChallengeError(
                    LoginOutcome.FAILED,
                    (
                        f"Could not resolve authenticated account handle for {self.selectors.display_name}. "
                        "Discovery aborted to prevent enumerating another account's feed."
                    ),
                    auth.url,
                )

            own_profile_url = self._build_own_profile_url(logged_in_handle)
            if _is_feed_or_explore_url(own_profile_url):
                raise BrowserChallengeError(
                    LoginOutcome.FAILED,
                    (
                        f"Discovery aborted: resolved target URL for {self.selectors.display_name} "
                        "is a feed or explore page, not a user profile."
                    ),
                    auth.url,
                )

            await page.goto(own_profile_url)
            if hasattr(page, "wait_for_profile_ready"):
                await page.wait_for_profile_ready()
            if hasattr(page, "refresh_url"):
                await page.refresh_url()
            cur_url = str(getattr(page, "url", "") or "")

            has_diagnostics = hasattr(page, "collect_profile_diagnostics")
            diag: dict[str, Any]
            if has_diagnostics:
                diag = await page.collect_profile_diagnostics(
                    expected_profile_url=own_profile_url,
                    expected_handle=logged_in_handle,
                )
                cur_url = str(diag.get("final_url") or cur_url)
            else:
                url_contains_handle = bool(
                    logged_in_handle and logged_in_handle in cur_url.lower()
                )
                diag = {
                    "resolved_profile_url": own_profile_url,
                    "final_url": cur_url,
                    "url_contains_handle": url_contains_handle,
                    "ready_state": "unknown",
                    "has_profile_root": False,
                    "p_all": 0,
                    "reel_all": 0,
                    "tv_all": 0,
                    "p_main": 0,
                    "reel_main": 0,
                    "tv_main": 0,
                    "article_count": 0,
                    "login_wall_marker": False,
                    "challenge_marker": False,
                }
                logger.info(
                    "profile_diagnostics resolved_profile_url=%s final_url=%s url_contains_handle=%s "
                    "ready_state=%s has_profile_root=%s p_all=%d reel_all=%d tv_all=%d "
                    "p_main=%d reel_main=%d tv_main=%d article_count=%d login_wall=%s challenge=%s",
                    sanitize_challenge_url(own_profile_url),
                    sanitize_challenge_url(cur_url),
                    url_contains_handle,
                    "unknown",
                    False,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    False,
                    False,
                )

            # Outcome 1: final URL is not the authenticated profile -> fail closed.
            if (
                cur_url
                and cur_url != "about:blank"
                and (
                    _is_feed_or_explore_url(cur_url)
                    or not self._url_matches_profile(cur_url, logged_in_handle)
                )
            ):
                raise BrowserChallengeError(
                    LoginOutcome.FAILED,
                    (
                        f"Discovery aborted: browser landed on {sanitize_challenge_url(cur_url)} "
                        f"instead of {self.selectors.display_name} profile @{logged_in_handle}."
                    ),
                    sanitize_challenge_url(cur_url),
                )

            # Outcome 2: on profile URL, but page shows a challenge or login wall -> fail with reason.
            if diag.get("challenge_marker"):
                keep_open_for_challenge = True
                raise BrowserChallengeError(
                    LoginOutcome.NEEDS_USER,
                    (
                        f"Verification challenge detected on {self.selectors.display_name} profile "
                        f"@{logged_in_handle}; complete verification and retry."
                    ),
                    sanitize_challenge_url(cur_url),
                )
            if diag.get("login_wall_marker"):
                raise BrowserChallengeError(
                    LoginOutcome.FAILED,
                    (
                        f"Login wall detected on {self.selectors.display_name} profile "
                        f"@{logged_in_handle}; reconnect {self.selectors.display_name} in the Platform Session Vault."
                    ),
                    sanitize_challenge_url(cur_url),
                )

            # Never treat an incomplete load as an empty profile.
            ready_state = str(diag.get("ready_state") or "").lower()
            if has_diagnostics and ready_state != "complete":
                message = (
                    f"page_not_ready: {self.selectors.display_name} profile @{logged_in_handle} "
                    f"did not finish loading (ready_state={ready_state or 'unknown'})."
                )
                if hasattr(page, "last_empty_reason"):
                    page.last_empty_reason = "page_not_ready"
                if hasattr(page, "last_empty_message"):
                    page.last_empty_message = message
                logger.warning(
                    "discovery_page_not_ready platform=%s user_id=%s handle=%s final_url=%s ready_state=%s",
                    self.slug,
                    user_id,
                    logged_in_handle,
                    sanitize_challenge_url(cur_url),
                    ready_state or "unknown",
                )
                raise BrowserChallengeError(
                    LoginOutcome.FAILED,
                    message,
                    sanitize_challenge_url(cur_url),
                )

            if not hasattr(page, "extract_feed_items"):
                return []

            try:
                items = await page.extract_feed_items(max_items=max_items)
            except SessionReconnectRequiredError as exc:
                raise BrowserChallengeError(
                    LoginOutcome.FAILED,
                    str(exc),
                    sanitize_challenge_url(cur_url),
                ) from exc

            scoped: list[DiscoveredItem] = []
            for item in items:
                item_owner = canonicalize_handle(
                    item.author_handle, self.platform_slug
                ) or canonicalize_handle(item.source_url, self.platform_slug)
                if item_owner != logged_in_handle:
                    logger.warning(
                        "Discarding item outside authenticated account scope "
                        "platform=%s user_id=%s expected_handle=%s item_owner=%s url=%s",
                        self.slug,
                        user_id,
                        logged_in_handle,
                        item_owner or "unknown",
                        sanitize_challenge_url(item.source_url),
                    )
                    continue
                scoped.append(
                    item.model_copy(
                        update={
                            "author_handle": item.author_handle or logged_in_handle,
                            "metadata": {
                                **item.metadata,
                                "from_authenticated_feed": True,
                                "authenticated_session_handle": logged_in_handle,
                                "owner_handle": logged_in_handle,
                            },
                        }
                    )
                )

            # Outcome 3: on profile URL, fully loaded, no login/challenge wall, genuinely zero items.
            if not scoped:
                has_links = (
                    int(diag.get("p_all") or 0)
                    + int(diag.get("reel_all") or 0)
                    + int(diag.get("tv_all") or 0)
                ) > 0
                has_profile_root = bool(diag.get("has_profile_root", False))
                if has_links:
                    reason = "all_items_filtered_out_of_scope"
                    message = (
                        f"{self.selectors.display_name} profile @{logged_in_handle} had candidate links "
                        "but none matched the authenticated owner handle."
                    )
                elif has_diagnostics and not has_profile_root:
                    reason = "page_not_ready"
                    message = (
                        f"page_not_ready: {self.selectors.display_name} profile @{logged_in_handle} "
                        "reached ready_state=complete without a profile root element."
                    )
                    if hasattr(page, "last_empty_reason"):
                        page.last_empty_reason = reason
                    if hasattr(page, "last_empty_message"):
                        page.last_empty_message = message
                    logger.warning(
                        "discovery_page_not_ready platform=%s user_id=%s handle=%s final_url=%s reason=%s",
                        self.slug,
                        user_id,
                        logged_in_handle,
                        sanitize_challenge_url(cur_url),
                        "missing_profile_root",
                    )
                    raise BrowserChallengeError(
                        LoginOutcome.FAILED,
                        message,
                        sanitize_challenge_url(cur_url),
                    )
                else:
                    reason = "genuinely_no_posts"
                    message = (
                        f"{self.selectors.display_name} profile @{logged_in_handle} loaded cleanly "
                        f"(ready_state={diag.get('ready_state', 'unknown')}) with zero post links."
                    )
                if hasattr(page, "last_empty_reason"):
                    page.last_empty_reason = reason
                if hasattr(page, "last_empty_message"):
                    page.last_empty_message = message
                logger.info(
                    "discovery_empty platform=%s user_id=%s handle=%s final_url=%s reason=%s detail=%s",
                    self.slug,
                    user_id,
                    logged_in_handle,
                    sanitize_challenge_url(cur_url),
                    reason,
                    message,
                )

            return scoped
        finally:
            if page is not None and not keep_open_for_challenge:
                if hasattr(page, "close"):
                    with contextlib.suppress(Exception):
                        await page.close()
                self._sessions.close_live_page(user_id, self.platform_slug)

    async def delete_content(
        self,
        *,
        user_id: UUID,
        external_item_id: str,
        source_url: str,
        consent_verifier: Callable[[], None] | None = None,
    ) -> DeletionAttemptResult:
        """Navigate to deletion target via agent loop; verify consent and click once on commit."""
        page, auth = await self.ensure_authenticated(user_id)
        try:
            if auth.outcome == LoginOutcome.NEEDS_USER:
                return DeletionAttemptResult(
                    success=False,
                    requires_user_action=True,
                    challenge_reason=auth.reason,
                    challenge_url=auth.url,
                    login_outcome=LoginOutcome.NEEDS_USER,
                    error_code="needs_user_challenge",
                    status_note=f"Session requires user challenge ({auth.reason}); run halted.",
                )
            if auth.outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
                return DeletionAttemptResult(
                    success=False,
                    blocked_by_platform=True,
                    login_outcome=LoginOutcome.BLOCKED_BY_PLATFORM,
                    error_code="blocked_by_platform",
                    status_note=auth.reason or "Blocked by platform; run halted.",
                )
            if auth.outcome != LoginOutcome.LOGGED_IN:
                return DeletionAttemptResult(
                    success=False,
                    login_outcome=auth.outcome,
                    error_code="session_unauthenticated",
                    status_note=auth.reason or "Session authentication failed.",
                )

            try:
                self._sessions.assert_budget_available(user_id, self.platform_slug)
            except SessionBlockedError as exc:
                return DeletionAttemptResult(
                    success=False,
                    blocked_by_platform=True,
                    login_outcome=LoginOutcome.BLOCKED_BY_PLATFORM,
                    error_code="blocked_cooldown_active",
                    status_note=str(exc),
                )
            except (SessionBudgetExceededError, PermissionError) as exc:
                return DeletionAttemptResult(
                    success=False,
                    blocked_by_platform=False,
                    error_code="budget_exceeded",
                    status_note=str(exc),
                )

            # Fixed documented client-side rate-limit interval (zero randomization, zero retries)
            await self._pause(self.selectors.rate_limit_interval_seconds)

            # Step 1: Open item's own page and verify still logged in
            await page.goto(source_url)
            mid_state = await self.classify_page_state(page)
            if mid_state.outcome == LoginOutcome.NEEDS_USER:
                self._sessions.mark_needs_user(
                    user_id,
                    self.platform_slug,
                    reason=mid_state.reason or "challenge",
                    url=mid_state.url or source_url,
                )
                return DeletionAttemptResult(
                    success=False,
                    requires_user_action=True,
                    challenge_reason=mid_state.reason,
                    challenge_url=mid_state.url,
                    login_outcome=LoginOutcome.NEEDS_USER,
                    error_code="mid_run_challenge",
                    status_note="Mid-run challenge triggered; batch aborted.",
                )
            if mid_state.outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
                self._sessions.mark_blocked(
                    user_id,
                    self.platform_slug,
                    reason=mid_state.reason or "blocked",
                    block_type="platform_block",
                )
                return DeletionAttemptResult(
                    success=False,
                    blocked_by_platform=True,
                    login_outcome=LoginOutcome.BLOCKED_BY_PLATFORM,
                    error_code="blocked_by_platform",
                    status_note="Platform block detected mid-run; batch aborted.",
                )

            # Step 2: Agent-driven deletion loop; commit guard runs inside the agent.
            # ConsentViolationError propagates immediately out of run_deletion if raised by consent_verifier.
            del_result = await run_deletion(
                page,
                target_id=external_item_id,
                target_url=source_url,
                consent_verifier=consent_verifier,
                model_caller=self._nav_model_caller,
                max_steps=self._nav_max_steps,
                confirms_before_deleting=self.selectors.confirms_before_deleting,
            )
            if del_result.status == "challenge":
                self._sessions.mark_needs_user(
                    user_id,
                    self.platform_slug,
                    reason="challenge",
                    url=sanitize_challenge_url(str(getattr(page, "url", source_url))),
                )
                return DeletionAttemptResult(
                    success=False,
                    requires_user_action=True,
                    challenge_reason="challenge",
                    challenge_url=sanitize_challenge_url(str(getattr(page, "url", source_url))),
                    login_outcome=LoginOutcome.NEEDS_USER,
                    error_code="mid_run_challenge",
                    status_note=del_result.reason,
                )
            if del_result.status == "login_wall":
                return DeletionAttemptResult(
                    success=False,
                    login_outcome=LoginOutcome.FAILED,
                    error_code="session_unauthenticated",
                    status_note=del_result.reason,
                )
            if del_result.status in ("step_limit", "time_limit"):
                # Cap hits are UNKNOWN: never recorded as FAILED or removed.
                return DeletionAttemptResult(
                    success=False,
                    error_code="deletion_unknown",
                    status_note=(
                        f"UNKNOWN: deletion agent hit {del_result.status} "
                        f"({del_result.reason}); recorded once and skipped."
                    ),
                )
            if del_result.status != "committed":
                return DeletionAttemptResult(
                    success=False,
                    error_code=f"deletion_{del_result.status}",
                    status_note=(
                        f"Deletion agent stopped before commit ({del_result.status}): "
                        f"{del_result.reason} (recorded once and skipped)."
                    ),
                )

            # Step 3: Read-only recheck — navigate fresh to the post URL and determine removal state.
            # Retries are safe (idempotent reads); never treats timeout as FAILED.
            recheck = await verify_deletion(
                page,
                source_url,
                gone_selectors=(self.selectors.deletion_confirmed_indicator,),
                present_selectors=(
                    self.selectors.feed_item_selector,
                    self.selectors.menu_button,  # more-options button is only present on a live post
                ),
                unavailable_markers=self.selectors.unavailable_markers,
                diagnostic_selectors={
                    "authenticated": self.selectors.authenticated_indicator,
                    "feed_item": self.selectors.feed_item_selector,
                    "menu_button": self.selectors.menu_button,
                    "gone": self.selectors.deletion_confirmed_indicator,
                },
            )

            if recheck == "failed":
                return DeletionAttemptResult(
                    success=False,
                    error_code="deletion_not_confirmed",
                    status_note="Deletion committed but post still appears present.",
                )
            if recheck == "unknown":
                return DeletionAttemptResult(
                    success=False,
                    error_code="deletion_unknown",
                    status_note="Deletion committed but post-removal state could not be determined.",
                )

            # recheck == "removed": consume budget and return success.
            try:
                self._sessions.check_and_consume_action_budget(user_id, self.platform_slug)
            except (SessionBudgetExceededError, PermissionError) as exc:
                return DeletionAttemptResult(
                    success=True,
                    external_request_id=external_item_id,
                    status_note=f"Agent-navigated UI deletion confirmed (budget notice: {exc}).",
                )

            return DeletionAttemptResult(
                success=True,
                external_request_id=external_item_id,
                status_note="Agent-navigated UI deletion confirmed (pending dual-view verification).",
            )
        finally:
            if page is not None:
                if hasattr(page, "close"):
                    with contextlib.suppress(Exception):
                        await page.close()
                self._sessions.close_live_page(user_id, self.platform_slug)

    async def check_public_accessibility(self, source_url: str) -> dict[str, Any]:
        """Re-fetch public URL without cookies; primary gone signal is HTTP 404/410, text corroborates."""
        async with httpx.AsyncClient(
            transport=self._public_transport, follow_redirects=True, timeout=10.0
        ) as client:
            try:
                resp = await client.get(source_url)
                final_url = str(resp.url).lower()
                body_lower = resp.text.lower()
                login_wall = any(m in final_url for m in self.selectors.login_wall_url_markers) or any(
                    m in body_lower for m in self.selectors.login_wall_body_markers
                )
                unavailable = any(m in body_lower for m in self.selectors.unavailable_markers)
                return {
                    "url": source_url,
                    "http_status": resp.status_code,
                    "login_wall": login_wall,
                    "unavailable_text": unavailable,
                    "accessible": resp.status_code == 200 and not login_wall and not unavailable,
                }
            except httpx.HTTPError as exc:
                return {"url": source_url, "http_status": None, "accessible": None, "error": str(exc)}

    @staticmethod
    def _combine_verification_views(
        *,
        public_probe: dict[str, Any],
        auth_absent: bool | None,
        auth_note: str | None = None,
    ) -> VerificationProbeResult:
        pub_status = public_probe.get("http_status")
        pub_login_wall = bool(public_probe.get("login_wall"))
        pub_unavailable = bool(public_probe.get("unavailable_text"))
        # Primary gone signal is structural HTTP 404/410; text markers only corroborate.
        pub_absent = pub_status in (404, 410) or pub_unavailable
        pub_accessible = public_probe.get("accessible") is True

        if pub_login_wall:
            return VerificationProbeResult(
                outcome=VerificationOutcome.INCONCLUSIVE,
                http_status=pub_status,
                api_confirmed_absent=auth_absent,
                notes="Public URL hit a login wall (URL or body); reported honestly as INCONCLUSIVE.",
            )
        if pub_absent and auth_absent is False:
            return VerificationProbeResult(
                outcome=VerificationOutcome.VISIBILITY_CHANGED,
                http_status=pub_status,
                api_confirmed_absent=False,
                notes=(
                    "Visibility restricted / shadow-removed: gone publicly (404/410) "
                    "but still visible in authenticated view."
                ),
            )
        if pub_accessible and auth_absent is True:
            return VerificationProbeResult(
                outcome=VerificationOutcome.STILL_PUBLICLY_AVAILABLE,
                http_status=pub_status,
                api_confirmed_absent=True,
                notes="Disagreement: absent in authenticated view but still publicly accessible.",
            )
        if auth_absent is False or pub_accessible:
            return VerificationProbeResult(
                outcome=VerificationOutcome.STILL_PUBLICLY_AVAILABLE,
                http_status=pub_status,
                api_confirmed_absent=auth_absent,
                notes="Item still visible in authenticated or public view.",
            )
        if auth_absent is True and pub_absent:
            return VerificationProbeResult(
                outcome=VerificationOutcome.CONFIRMED_REMOVED,
                http_status=pub_status,
                api_confirmed_absent=True,
                notes="Both authenticated view and public re-fetch agree item is removed.",
            )
        if pub_absent:
            return VerificationProbeResult(
                outcome=VerificationOutcome.PUBLICLY_INACCESSIBLE,
                http_status=pub_status,
                api_confirmed_absent=auth_absent,
                notes=auth_note or "Public URL returned 404/410 without authenticated confirmation.",
            )
        return VerificationProbeResult(
            outcome=VerificationOutcome.INCONCLUSIVE,
            http_status=pub_status,
            api_confirmed_absent=auth_absent,
            notes=auth_note or "Verification signals incomplete.",
        )

    async def verify_batch_removals(
        self,
        *,
        items: list[dict[str, str | None]],
        user_id: UUID | None = None,
    ) -> dict[str, VerificationProbeResult]:
        """Verify a batch opening at most ONE authenticated session and rate-limiting the pass."""
        if user_id is not None and self._rate_limiter is not None:
            self._rate_limiter.check_and_consume(str(user_id), self.slug)

        public_probes: dict[str, dict[str, Any]] = {}
        for item in items:
            url = str(item.get("source_url") or "")
            if url:
                public_probes[url] = await self.check_public_accessibility(url)

        auth_map: dict[str, bool | None] = {u: None for u in public_probes}
        auth_note: str | None = None
        page: Any = None
        opened_short_session = False

        if user_id is not None and public_probes:
            existing_page = self._sessions.get_active_page(user_id, self.platform_slug)
            if existing_page is not None:
                page = existing_page
            else:
                try:
                    page, auth = await self.ensure_authenticated(user_id)
                except ProfileLockError as exc:
                    auth_note = f"Profile lock held; verification deferred ({exc})."
                    page = None
                    auth = None
                if auth is not None and auth.outcome != LoginOutcome.LOGGED_IN:
                    if page is not None:
                        self._sessions.close_live_page(user_id, self.platform_slug)
                    reason_l = (auth.reason or "").lower()
                    if "lock" in reason_l:
                        auth_note = f"Profile lock held; verification deferred ({auth.reason})."
                    else:
                        auth_note = f"Authenticated verification unavailable ({auth.reason or auth.outcome.value})."
                    page = None
                elif page is not None:
                    opened_short_session = True

        try:
            if page is not None:
                # Single profile extract for batch diff; fall back to per-URL only if needed.
                visible_urls: set[str] | None = None
                if len(public_probes) > 1 and hasattr(page, "extract_feed_items"):
                    try:
                        feed_items = await page.extract_feed_items(max_items=max(50, len(public_probes) * 5))
                        visible_urls = {i.source_url.rstrip("/").lower() for i in feed_items if i.source_url}
                    except (RuntimeError, TimeoutError, OSError, ValueError):
                        visible_urls = None

                for url in public_probes:
                    norm_u = url.rstrip("/").lower()
                    if visible_urls is not None and norm_u in visible_urls:
                        auth_map[url] = False
                        continue
                    await page.goto(url)
                    if await self._is_logged_out(page) or not await self._is_logged_in(page):
                        # Rule: A logged-out page is NEVER read as "item not found" -> INCONCLUSIVE
                        return {
                            u: VerificationProbeResult(
                                outcome=VerificationOutcome.INCONCLUSIVE,
                                http_status=public_probes[u].get("http_status"),
                                api_confirmed_absent=None,
                                notes="Authenticated view was logged out; cannot confirm removal.",
                            )
                            for u in public_probes
                        }
                    auth_map[url] = not await page.has_selector(self.selectors.feed_item_selector)
        finally:
            if opened_short_session and user_id is not None:
                self._sessions.close_live_page(user_id, self.platform_slug)

        results: dict[str, VerificationProbeResult] = {}
        for url, probe in public_probes.items():
            if auth_note and "lock held" in auth_note.lower() and auth_map[url] is None:
                results[url] = VerificationProbeResult(
                    outcome=VerificationOutcome.INCONCLUSIVE,
                    http_status=probe.get("http_status"),
                    api_confirmed_absent=None,
                    notes=auth_note,
                )
            else:
                results[url] = self._combine_verification_views(
                    public_probe=probe,
                    auth_absent=auth_map[url],
                    auth_note=auth_note,
                )
        return results

    async def verify_item_removal(
        self,
        *,
        external_item_id: str | None,
        source_url: str,
        user_id: UUID | None = None,
    ) -> VerificationProbeResult:
        """Dual-view verification delegating to single-session verify_batch_removals."""
        res_map = await self.verify_batch_removals(
            items=[{"external_item_id": external_item_id, "source_url": source_url}],
            user_id=user_id,
        )
        return res_map[source_url]

"""Guided interactive browser login flow manager and shared session validation/probe helper."""

import inspect
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from backend.config import Settings
from backend.database.repositories import TerminatorRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import PLATFORM_SELECTORS
from backend.integrations.social_media.browser.session_manager import (
    PersistentProfileDeleteTrigger,
    ProfileFileLock,
    SessionManager,
)
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import (
    ConnectSessionStartResponse,
    ConnectSessionStatus,
    ConnectSessionStatusResponse,
    ConsentActionType,
    ConsentGrantRequest,
    LoginOutcome,
    MessageRole,
    MessageType,
    PlatformSlug,
    VaultAccountStatusRead,
    VaultErrorCode,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import (
    PLATFORM_SESSION_SPECS,
    cookie_matches_platform_domain,
    encode_persistent_profile_state,
    has_valid_session_cookie,
    resolve_session_expiry_from_cookies,
    validate_storage_state,
)
from backend.services.audit_service import AuditService
from backend.services.event_bus import CampaignEventBus

logger = logging.getLogger(__name__)


class SessionHealthProbeError(RuntimeError):
    """Raised when an imported or captured session fails isolated 0700 home-page probing."""


class InteractiveBrowserUnavailableError(RuntimeError):
    """Raised when interactive guided login cannot run in this server/headless runtime."""

    def __init__(self, platform: PlatformSlug, detail: str | None = None) -> None:
        self.error_code = VaultErrorCode.INTERACTIVE_BROWSER_UNAVAILABLE
        self.fallback_endpoint = f"/api/v1/accounts/vault/{platform.value}/import-session"
        super().__init__(
            detail
            or (
                f"Interactive browser login is unavailable in this runtime environment. "
                f"Use the session import endpoint instead: POST {self.fallback_endpoint}"
            )
        )


async def _close_page(page: Any) -> None:
    if page is None:
        return
    if hasattr(page, "close"):
        res = page.close()
        if inspect.isawaitable(res):
            await res
    elif hasattr(page, "close_background"):
        page.close_background()


def filter_captured_storage_state(
    platform: PlatformSlug, raw_state: dict[str, Any]
) -> dict[str, Any]:
    """Filter Playwright-captured storageState to the platform's exact domain and origin allowlist."""
    spec = PLATFORM_SESSION_SPECS[platform]
    raw_cookies = raw_state.get("cookies") if isinstance(raw_state, dict) else []
    filtered_cookies = [
        c
        for c in (raw_cookies or [])
        if isinstance(c, dict)
        and str(c.get("domain", "")).strip().lower() in spec.allowed_domains
    ]
    raw_origins = raw_state.get("origins") if isinstance(raw_state, dict) else []
    filtered_origins: list[dict[str, Any]] = []
    for orig in raw_origins or []:
        if not isinstance(orig, dict) or not isinstance(orig.get("origin"), str):
            continue
        from urllib.parse import urlparse

        host = (urlparse(orig["origin"]).hostname or "").lower()
        if host in spec.allowed_origin_hosts:
            filtered_origins.append(orig)
    return {"cookies": filtered_cookies, "origins": filtered_origins}


def has_required_auth_cookies(platform: PlatformSlug, raw_state: dict[str, Any]) -> bool:
    """Return True only when all required platform auth cookies exist with non-empty values."""
    spec = PLATFORM_SESSION_SPECS[platform]
    raw_cookies = raw_state.get("cookies") if isinstance(raw_state, dict) else []
    cookie_values: dict[str, str] = {}
    for entry in raw_cookies or []:
        if not isinstance(entry, dict):
            continue
        domain = str(entry.get("domain", "")).strip().lower()
        if domain not in spec.allowed_domains:
            continue
        name = str(entry.get("name", "")).strip()
        val = str(entry.get("value", "")).strip()
        if name and val:
            cookie_values[name] = val
    return all(cookie_values.get(req) for req in spec.required_cookies)


async def validate_probe_and_store_session(
    *,
    platform: PlatformSlug,
    raw_state: dict[str, Any],
    consent_text_version: str,
    campaign_id: UUID | None,
    user_id: UUID,
    settings: Settings,
    repo: TerminatorRepository,
    encryptor: TokenEncryptor,
    session_manager: SessionManager,
    registry: SocialConnectorRegistry,
    audit: AuditService,
    bus: CampaignEventBus,
    audit_action: str = "vault.session_imported",
    filter_to_allowlist: bool = False,
) -> VaultAccountStatusRead:
    """Validate storageState, run isolated 0700 health probe, encrypt, and persist vault session."""
    candidate_state = (
        filter_captured_storage_state(platform, raw_state) if filter_to_allowlist else raw_state
    )
    validated = validate_storage_state(
        platform,
        candidate_state,
        min_remaining_seconds=600,
        session_ttl_hours=settings.session_ttl_hours,
        max_cookie_ttl_days=settings.max_imported_session_days,
    )

    if session_manager._page_factory is None:
        raise SessionHealthProbeError(
            "Session health probe cannot run because no browser page factory is configured. "
            "Refusing to store an unverified session; nothing stored."
        )

    selectors = PLATFORM_SELECTORS[platform]
    connector = registry.get(platform)
    with session_manager.ephemeral_profile(user_id, platform) as probe_dir:
        page = session_manager._page_factory(probe_dir)
        try:
            if hasattr(page, "hydrate_session"):
                await page.hydrate_session(validated.cookies, validated.origins)
            await page.goto(selectors.home_url)
            if isinstance(connector, BrowserSessionConnector):
                probe_res = await connector.classify_page_state(page)
            else:
                logged_in = await page.has_selector(selectors.authenticated_indicator)
                probe_res = type(
                    "_Probe",
                    (),
                    {
                        "outcome": LoginOutcome.LOGGED_IN if logged_in else LoginOutcome.FAILED,
                        "reason": "Session probe failed." if not logged_in else None,
                    },
                )()
        finally:
            await _close_page(page)

    if probe_res.outcome != LoginOutcome.LOGGED_IN:
        raise SessionHealthProbeError(
            f"Session health probe failed ({probe_res.outcome.value}): "
            f"{probe_res.reason or 'Session is logged out or challenged.'} Nothing stored."
        )

    encrypted_state = encryptor.encrypt(validated.to_storage_state_json())
    verified_at = datetime.now(UTC)
    expiry_source = validated.expiry_source
    vault_status = repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state=encrypted_state,
        session_expires_at=validated.effective_expires_at,
        last_verified_at=verified_at,
        expiry_source=expiry_source,
    )
    session_manager.mark_active(
        user_id,
        platform,
        expires_at=validated.effective_expires_at,
    )
    repo.grant_consent(
        user_id,
        ConsentGrantRequest(
            vault_id=vault_status.id,
            action_type=ConsentActionType.VAULT_CREDENTIAL,
            consent_text_version=consent_text_version,
        ),
        platform_slug=platform,
    )
    audit.log_user_action(
        user_id=user_id,
        action=audit_action,
        resource_type="credential_vault",
        resource_id=vault_status.id,
        metadata={
            "platform": platform.value,
            "expires_at": validated.effective_expires_at.isoformat(),
        },
    )
    if campaign_id is not None and repo.get_campaign(user_id, campaign_id) is not None:
        prog = repo.create_campaign_message(
            user_id=user_id,
            campaign_id=campaign_id,
            role=MessageRole.SYSTEM,
            message_type=MessageType.PROGRESS_UPDATE,
            payload={
                "stage": "vault",
                "status": "completed",
                "platform": platform.value,
                "message": (
                    f"{platform.value.title()} session verified and encrypted in Credential Vault "
                    f"(expires {validated.effective_expires_at.isoformat()})."
                ),
            },
        )
        await bus.publish(
            user_id=user_id,
            campaign_id=campaign_id,
            event_type=MessageType.PROGRESS_UPDATE.value,
            data=prog.model_dump(mode="json"),
        )
    return vault_status


@dataclass
class _ConnectFlow:
    flow_id: UUID
    user_id: UUID
    platform: PlatformSlug
    login_url: str
    profile_dir: Any
    consent_text_version: str
    campaign_id: UUID | None
    expires_at: datetime
    status: ConnectSessionStatus
    page: Any = None
    lock: ProfileFileLock | None = None
    detail: str = ""
    account_label: str | None = None
    session_expires_at: datetime | None = None
    expiry_source: str | None = None
    vault_status: VaultAccountStatusRead | None = None


class ConnectSessionService:
    """Manages interactive guided Chrome persistent-profile login without passwords or DevTools."""

    def __init__(
        self,
        *,
        reaper_interval_seconds: float = 300.0,
        terminal_retention: timedelta = timedelta(hours=24),
    ) -> None:
        self._flows: dict[UUID, _ConnectFlow] = {}
        self._reaper_interval = reaper_interval_seconds
        self._terminal_retention = terminal_retention
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    def start_reaper(self, repo: TerminatorRepository) -> None:
        """Schedule startup + periodic reaping of expired and old terminal flow_state rows."""
        self.reap_flows(repo=repo)
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_stop.clear()

        def _loop() -> None:
            while not self._reaper_stop.wait(self._reaper_interval):
                try:
                    self.reap_flows(repo=repo)
                except Exception as exc:  # noqa: BLE001 - keep reaper thread alive
                    logger.warning("flow_state reaper failed (%s: %s).", type(exc).__name__, exc)

        self._reaper_thread = threading.Thread(target=_loop, daemon=True, name="flow-state-reaper")
        self._reaper_thread.start()

    def stop_reaper(self) -> None:
        self._reaper_stop.set()
        if self._reaper_thread is not None:
            self._reaper_thread.join(timeout=2.0)
            self._reaper_thread = None

    def reap_flows(
        self,
        *,
        repo: TerminatorRepository,
        now: datetime | None = None,
        terminal_retention: timedelta | None = None,
    ) -> int:
        return int(
            repo.reap_flow_states(
                now=now or datetime.now(UTC),
                terminal_retention=terminal_retention or self._terminal_retention,
            )
        )

    def _persist_flow(self, repo: TerminatorRepository | None, flow: _ConnectFlow) -> None:
        if repo is None:
            return
        try:
            repo.upsert_flow_state(
                flow_id=flow.flow_id,
                user_id=flow.user_id,
                platform_slug=flow.platform,
                login_url=flow.login_url,
                profile_dir=str(flow.profile_dir or ""),
                consent_text_version=flow.consent_text_version,
                campaign_id=flow.campaign_id,
                status=flow.status,
                detail=flow.detail,
                expires_at=flow.expires_at,
                account_label=flow.account_label,
                session_expires_at=flow.session_expires_at,
                expiry_source=flow.expiry_source,
                vault_status_json=(
                    flow.vault_status.model_dump(mode="json")
                    if flow.vault_status is not None
                    else None
                ),
            )
        except Exception as exc:  # noqa: BLE001 - do not crash live connect flow on transient write error
            logger.warning("Failed to persist flow_state (%s: %s).", type(exc).__name__, exc)

    def recover_or_fail_orphaned_flow(
        self,
        *,
        user_id: UUID,
        platform: PlatformSlug,
        flow_id: UUID,
        repo: TerminatorRepository,
    ) -> ConnectSessionStatusResponse | None:
        """If a persisted flow has no in-memory browser after restart, mark it failed immediately."""
        rec = repo.get_flow_state(user_id, flow_id)
        if rec is None or rec["platform_slug"] != platform:
            return None
        status_val: ConnectSessionStatus = rec["status"]
        detail = str(rec.get("detail") or "")
        if status_val in ("awaiting_login", "challenge_detected"):
            status_val = "failed"
            detail = (
                "The login session browser closed because the server restarted. "
                "Please reconnect the platform to start a fresh login window."
            )
            repo.upsert_flow_state(
                flow_id=flow_id,
                user_id=user_id,
                platform_slug=platform,
                login_url=rec["login_url"],
                profile_dir=rec.get("profile_dir", ""),
                consent_text_version=rec.get("consent_text_version", "2026-12-session-v1"),
                campaign_id=rec.get("campaign_id"),
                status=status_val,
                detail=detail,
                expires_at=rec["expires_at"],
            )
        vault_status = (
            VaultAccountStatusRead(**rec["vault_status_json"])
            if rec.get("vault_status_json")
            else None
        )
        return ConnectSessionStatusResponse(
            flow_id=flow_id,
            platform=platform,
            status=status_val,
            login_url=rec["login_url"],
            expires_at=rec["expires_at"],
            detail=detail,
            account_label=rec.get("account_label"),
            session_expires_at=rec.get("session_expires_at"),
            expiry_source=rec.get("expiry_source"),
            vault_status=vault_status,
        )

    async def start_flow(
        self,
        *,
        user_id: UUID,
        platform: PlatformSlug,
        consent_text_version: str,
        campaign_id: UUID | None,
        settings: Settings,
        session_manager: SessionManager,
    ) -> ConnectSessionStartResponse:
        # Remove only already-terminal flow entries; never silently kill an active lock holder.
        for existing_id, existing in list(self._flows.items()):
            if (
                existing.user_id == user_id
                and existing.platform == platform
                and existing.status in ("completed", "failed", "expired")
            ):
                self._flows.pop(existing_id, None)

        selectors = PLATFORM_SELECTORS[platform]
        # Fail before acquiring any profile lock when headless or no visible browser factory exists.
        factory = session_manager.get_visible_page_factory()
        if settings.browser_headless or factory is None:
            raise InteractiveBrowserUnavailableError(platform)

        profile_dir = session_manager.persistent_profile_path(user_id, platform, create=False)
        session_manager.restore_persistent_profile_if_encrypted(user_id, platform, profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        logger.info(
            "connect_session start platform=%s profile_path=%s",
            platform.value,
            str(profile_dir),
        )
        lock = session_manager.acquire_profile_lock(profile_dir)

        try:
            page = factory(profile_dir)
        except (RuntimeError, OSError) as exc:
            lock.release()
            raise InteractiveBrowserUnavailableError(
                platform,
                (
                    f"Interactive browser failed to launch ({type(exc).__name__}: {exc}). "
                    f"Use POST /api/v1/accounts/vault/{platform.value}/import-session instead."
                ),
            ) from exc
        except Exception:
            lock.release()
            raise

        flow_id = uuid4()
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=settings.connect_session_timeout_seconds)

        # Probe internet / reCAPTCHA origin reachability in the same browser context first
        probe_url = "https://www.google.com/generate_204"
        probe_status: int | None = None
        probe_error: str | None = None
        if hasattr(page, "check_reachability"):
            reachability_ok = bool(await page.check_reachability(probe_url))
            probe_status = getattr(page, "last_reachability_status", None)
            probe_error = getattr(page, "last_reachability_error", None)
        else:
            logger.info("reachability_probe starting target_url=%s timeout_ms=%d", probe_url, 15_000)
            t0 = time.perf_counter()
            try:
                resp = await page.goto(probe_url)
                elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                probe_status = getattr(resp, "status", None) if resp is not None else 204
                reachability_ok = probe_status == 204
                logger.info(
                    "reachability_probe outcome=%s target_url=%s timeout_ms=%d elapsed_ms=%d status=%s",
                    "reachable" if reachability_ok else "unreachable",
                    probe_url,
                    15_000,
                    elapsed_ms,
                    probe_status,
                )
                if not reachability_ok:
                    probe_error = f"UnexpectedHTTPStatus: HTTP {probe_status} from {probe_url}"
            except (RuntimeError, TimeoutError, OSError, ValueError) as exc:
                elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                reachability_ok = False
                probe_error = f"{type(exc).__name__}: {exc}"
                logger.info(
                    "reachability_probe outcome=unreachable target_url=%s timeout_ms=%d elapsed_ms=%d status=none error=%s",
                    probe_url,
                    15_000,
                    elapsed_ms,
                    probe_error,
                )

        browser_channel = str(getattr(page, "browser_channel", "unknown"))
        reachability_outcome = "reachable" if reachability_ok else "unreachable"
        logger.info(
            "connect_session flow=%s platform=%s browser_channel=%s reachability=%s status=%s",
            flow_id,
            platform.value,
            browser_channel,
            reachability_outcome,
            probe_status,
        )

        if not reachability_ok:
            await _close_page(page)
            lock.release()
            fail_detail = (
                probe_error
                or "ReachabilityProbeError: Browser reachability probe did not return HTTP 204."
            )
            self._flows[flow_id] = _ConnectFlow(
                flow_id=flow_id,
                user_id=user_id,
                platform=platform,
                login_url=selectors.login_url,
                profile_dir=profile_dir,
                consent_text_version=consent_text_version,
                campaign_id=campaign_id,
                expires_at=expires_at,
                status="failed",
                page=None,
                lock=None,
                detail=fail_detail,
            )
            return ConnectSessionStartResponse(
                flow_id=flow_id,
                platform=platform,
                login_url=selectors.login_url,
                status="failed",
                expires_at=expires_at,
                detail=fail_detail,
                browser_channel=browser_channel,
                internet_reachable=False,
            )

        try:
            await page.goto(selectors.login_url)
        except Exception as exc:
            await _close_page(page)
            lock.release()
            raise RuntimeError(
                f"Failed to open {selectors.display_name} login window: {type(exc).__name__}"
            ) from exc

        detail_msg = f"Opened {selectors.display_name} login window. Waiting for sign-in."
        self._flows[flow_id] = _ConnectFlow(
            flow_id=flow_id,
            user_id=user_id,
            platform=platform,
            login_url=selectors.login_url,
            profile_dir=profile_dir,
            consent_text_version=consent_text_version,
            campaign_id=campaign_id,
            expires_at=expires_at,
            status="awaiting_login",
            page=page,
            lock=lock,
            detail=detail_msg,
        )
        self._persist_flow(getattr(session_manager, "_repo", None), self._flows[flow_id])
        return ConnectSessionStartResponse(
            flow_id=flow_id,
            platform=platform,
            login_url=selectors.login_url,
            status="awaiting_login",
            expires_at=expires_at,
            detail=detail_msg,
            browser_channel=browser_channel,
            internet_reachable=True,
        )

    def _to_response(self, flow: _ConnectFlow) -> ConnectSessionStatusResponse:
        return ConnectSessionStatusResponse(
            flow_id=flow.flow_id,
            platform=flow.platform,
            status=flow.status,
            login_url=flow.login_url,
            expires_at=flow.expires_at,
            detail=flow.detail,
            account_label=flow.account_label,
            session_expires_at=flow.session_expires_at,
            expiry_source=flow.expiry_source,
            vault_status=flow.vault_status,
        )

    async def poll_flow(
        self,
        *,
        user_id: UUID,
        platform: PlatformSlug,
        flow_id: UUID,
        settings: Settings,
        repo: TerminatorRepository,
        encryptor: TokenEncryptor,
        session_manager: SessionManager,
        registry: SocialConnectorRegistry,
        audit: AuditService,
        bus: CampaignEventBus,
        now: datetime | None = None,
    ) -> ConnectSessionStatusResponse:
        flow = self._flows.get(flow_id)
        if flow is None or flow.user_id != user_id or flow.platform != platform:
            recovered = self.recover_or_fail_orphaned_flow(
                user_id=user_id,
                platform=platform,
                flow_id=flow_id,
                repo=repo,
            )
            if recovered is not None:
                return recovered
            raise LookupError("Connect-session flow not found.")

        if flow.status in ("completed", "failed", "expired"):
            return self._to_response(flow)

        check_time = now or datetime.now(UTC)
        if check_time >= flow.expires_at:
            await _close_page(flow.page)
            flow.page = None
            if flow.lock is not None:
                flow.lock.release()
                flow.lock = None
            flow.status = "expired"
            flow.detail = "Login window timed out before sign-in completed. Nothing stored."
            return self._to_response(flow)

        # Passively observe page URL & selectors only (never click, type, focus, or export cookies)
        page = flow.page
        if page is None:
            flow.status = "failed"
            flow.detail = "Browser session closed before sign-in completed."
            return self._to_response(flow)

        if hasattr(page, "refresh_url"):
            await page.refresh_url()
        cur_url = str(getattr(page, "url", "") or "")
        selectors = PLATFORM_SELECTORS[platform]

        connector = registry.get(platform)
        if isinstance(connector, BrowserSessionConnector):
            state = await connector.classify_page_state(page)
            if state.outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
                await _close_page(flow.page)
                flow.page = None
                if flow.lock is not None:
                    flow.lock.release()
                    flow.lock = None
                flow.status = "failed"
                flow.detail = state.reason or "Platform blocked login attempt."
                logger.info(
                    "connect_session failed_without_session platform=%s profile_path=%s reason=%s",
                    platform.value,
                    str(flow.profile_dir),
                    "blocked_by_platform",
                )
                return self._to_response(flow)

            if state.outcome == LoginOutcome.NEEDS_USER:
                flow.status = "challenge_detected"
                flow.detail = (
                    f"A verification challenge ({state.reason or 'captcha/checkpoint'}) is blocking "
                    "sign-in. Complete the challenge or retry connecting."
                )
                logger.info(
                    "connect_session challenge_detected platform=%s profile_path=%s reason=%s",
                    platform.value,
                    str(flow.profile_dir),
                    state.reason or "verification",
                )
                return self._to_response(flow)
        else:
            cur_lower = cur_url.lower()
            matched_marker = next(
                (m for m in selectors.challenge_url_markers if m in cur_lower),
                None,
            )
            matched_sel = None
            if matched_marker is None:
                for sel, reason in selectors.challenge_indicators.items():
                    if await page.has_selector(sel):
                        matched_sel = reason
                        break
            if matched_marker is not None or matched_sel is not None:
                reason = matched_sel or "verification"
                flow.status = "challenge_detected"
                flow.detail = (
                    f"A verification challenge ({reason}) is blocking sign-in. "
                    "Complete the challenge or retry connecting."
                )
                return self._to_response(flow)

        # Read context cookies directly: ONLY a valid, non-empty, unexpired session cookie proves sign-in.
        # No URL change, DOM selector, or anonymous visitor cookies may ever mark sign-in complete.
        context_cookies: list[dict[str, Any]] = []
        if hasattr(page, "get_context_cookies"):
            context_cookies = await page.get_context_cookies()
        elif hasattr(page, "context_cookies"):
            context_cookies = list(getattr(page, "context_cookies", []) or [])

        cookie_ok, cookie_reason = has_valid_session_cookie(
            platform, context_cookies, now=check_time
        )
        if not cookie_ok:
            flow.status = "awaiting_login"
            return self._to_response(flow)

        # Signed in: verified session cookie present. Log safe metadata BEFORE closing context.
        verified_at = datetime.now(UTC)
        login_page = flow.page

        platform_cookie_metadata = [
            {
                "name": str(c.get("name", "")),
                "domain": str(c.get("domain", "")),
                "path": str(c.get("path", "")),
                "expires": c.get("expires"),
                "httpOnly": bool(c.get("httpOnly", False)),
            }
            for c in context_cookies
            if isinstance(c, dict)
            and cookie_matches_platform_domain(platform, str(c.get("domain", "")))
        ]
        logger.info(
            "connect_session cookie_diagnostic platform=%s profile_path=%s total_context_cookies=%d platform_cookies=%s session_cookie_status=%s",
            platform.value,
            str(flow.profile_dir),
            len(context_cookies),
            json.dumps(platform_cookie_metadata),
            cookie_reason,
        )

        flow.page = None
        await _close_page(login_page)
        if flow.lock is not None:
            flow.lock.release()
            flow.lock = None
        if flow.profile_dir is not None and flow.profile_dir.exists():
            session_manager.encrypt_persistent_profile_idle(user_id, platform, flow.profile_dir)

        # Never write credential_vault without a verified platform session cookie
        recheck_ok, recheck_reason = has_valid_session_cookie(
            platform, context_cookies, now=verified_at
        )
        if not recheck_ok:
            flow.status = "failed"
            flow.detail = (
                f"Sign-in did not establish a valid {selectors.display_name} session cookie "
                f"({recheck_reason}). Nothing stored."
            )
            return self._to_response(flow)

        resolved_expiry = resolve_session_expiry_from_cookies(
            platform,
            context_cookies,
            fallback_days=settings.persistent_session_fallback_days,
            now=verified_at,
        )
        session_expires_at = resolved_expiry.expires_at
        expiry_source = resolved_expiry.source
        profile_path_str = str(flow.profile_dir)
        encrypted_profile_ref = encryptor.encrypt(
            encode_persistent_profile_state(
                profile_path_str,
                expiry_source=expiry_source,
                verified_at=verified_at,
            )
        )
        vault_status = repo.upsert_session_vault(
            user_id=user_id,
            platform_slug=platform,
            encrypted_session_state=encrypted_profile_ref,
            session_expires_at=session_expires_at,
            profile_path=profile_path_str,
            last_verified_at=verified_at,
            expiry_source=expiry_source,
        )
        session_manager.mark_active(
            user_id,
            platform,
            expires_at=session_expires_at,
            profile_dir_name=profile_path_str,
        )
        repo.grant_consent(
            user_id,
            ConsentGrantRequest(
                vault_id=vault_status.id,
                action_type=ConsentActionType.VAULT_CREDENTIAL,
                consent_text_version=flow.consent_text_version,
            ),
            platform_slug=platform,
        )
        logger.info(
            "connect_session completed platform=%s mode=persistent_profile profile_path=%s expires_at=%s expiry_source=%s last_verified_at=%s",
            platform.value,
            profile_path_str,
            session_expires_at.isoformat(),
            expiry_source,
            verified_at.isoformat(),
        )
        audit.log_user_action(
            user_id=user_id,
            action="vault.session_connected",
            resource_type="credential_vault",
            resource_id=vault_status.id,
            metadata={
                "platform": platform.value,
                "mode": "persistent_profile",
                "expires_at": session_expires_at.isoformat(),
                "expiry_source": expiry_source,
                "last_verified_at": verified_at.isoformat(),
            },
        )
        if flow.campaign_id is not None and repo.get_campaign(user_id, flow.campaign_id) is not None:
            prog = repo.create_campaign_message(
                user_id=user_id,
                campaign_id=flow.campaign_id,
                role=MessageRole.SYSTEM,
                message_type=MessageType.PROGRESS_UPDATE,
                payload={
                    "stage": "vault",
                    "status": "completed",
                    "platform": platform.value,
                    "expiry_source": expiry_source,
                    "last_verified_at": verified_at.isoformat(),
                    "message": (
                        f"{selectors.display_name} persistent browser profile connected "
                        f"(expires {session_expires_at.isoformat()}, source={expiry_source})."
                    ),
                },
            )
            await bus.publish(
                user_id=user_id,
                campaign_id=flow.campaign_id,
                event_type=MessageType.PROGRESS_UPDATE.value,
                data=prog.model_dump(mode="json"),
            )

        flow.status = "completed"
        flow.account_label = f"{selectors.display_name} (connected session)"
        flow.session_expires_at = session_expires_at
        flow.expiry_source = expiry_source
        flow.vault_status = vault_status
        flow.detail = (
            f"{selectors.display_name} persistent profile connected and saved to Vault "
            f"(expiry_source={expiry_source})."
        )
        self._persist_flow(repo, flow)
        return self._to_response(flow)

    async def cancel_flow(
        self,
        *,
        user_id: UUID,
        platform: PlatformSlug,
        flow_id: UUID,
        session_manager: SessionManager,
    ) -> dict[str, str]:
        flow = self._flows.get(flow_id)
        if flow is None or flow.user_id != user_id or flow.platform != platform:
            raise LookupError("Connect-session flow not found.")
        await _close_page(flow.page)
        flow.page = None
        if flow.lock is not None:
            flow.lock.release()
            flow.lock = None
        if session_manager._repo.get_session_ciphertext(user_id, platform) is None:
            session_manager.wipe_persistent_profile(
                user_id,
                platform,
                trigger=PersistentProfileDeleteTrigger.USER_DISCONNECT,
            )
        if flow.status in ("awaiting_login", "challenge_detected"):
            flow.status = "failed"
            flow.detail = "Cancelled by user. Nothing stored."
        self._persist_flow(getattr(session_manager, "_repo", None), flow)
        return {"flow_id": str(flow_id), "platform": platform.value, "status": "cancelled"}

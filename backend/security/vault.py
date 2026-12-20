"""Session-import validator and encrypted Vault hydration boundary (zero password paths)."""

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import PlatformSlug, SessionExportInstructionsRead
from backend.security.encryption import TokenEncryptionError, TokenEncryptor


class VaultNotFoundError(LookupError):
    """Raised when no active imported session exists for (user_id, platform)."""


class SessionImportValidationError(ValueError):
    """Raised when imported Playwright storageState fails schema, domain, cookie, or expiry checks."""


@dataclass(frozen=True)
class PlatformSessionSpec:
    platform: PlatformSlug
    display_name: str
    required_cookies: tuple[str, ...]
    session_cookie_name: str
    registrable_domains: frozenset[str]
    primary_domains: frozenset[str]
    allowed_domains: frozenset[str]
    allowed_origin_hosts: frozenset[str]
    export_steps: tuple[str, ...]


PLATFORM_SESSION_SPECS: dict[PlatformSlug, PlatformSessionSpec] = {
    PlatformSlug.TWITTER: PlatformSessionSpec(
        platform=PlatformSlug.TWITTER,
        display_name="Twitter (X)",
        required_cookies=("auth_token", "ct0", "twid"),
        session_cookie_name="auth_token",
        registrable_domains=frozenset({"x.com", "twitter.com"}),
        primary_domains=frozenset(
            {"x.com", ".x.com", "www.x.com", "twitter.com", ".twitter.com"}
        ),
        allowed_domains=frozenset(
            {"x.com", ".x.com", "www.x.com", "api.x.com", "twitter.com", ".twitter.com"}
        ),
        allowed_origin_hosts=frozenset({"x.com", "www.x.com", "twitter.com", "www.twitter.com"}),
        export_steps=(
            "Sign into https://x.com in your own browser on your own device.",
            "Export your Playwright storageState JSON (cookies + optional origins) for x.com / twitter.com only.",
            "Verify the cookies list includes non-empty 'auth_token', 'ct0', and 'twid' cookies.",
            "Paste or upload the JSON into Terminator's Import Session dialog.",
        ),
    ),
    PlatformSlug.INSTAGRAM: PlatformSessionSpec(
        platform=PlatformSlug.INSTAGRAM,
        display_name="Instagram",
        required_cookies=("sessionid", "csrftoken", "ds_user_id"),
        session_cookie_name="sessionid",
        registrable_domains=frozenset({"instagram.com"}),
        primary_domains=frozenset({"instagram.com", ".instagram.com", "www.instagram.com"}),
        allowed_domains=frozenset({"instagram.com", ".instagram.com", "www.instagram.com"}),
        allowed_origin_hosts=frozenset({"instagram.com", "www.instagram.com"}),
        export_steps=(
            "Sign into https://www.instagram.com in your own browser on your own device.",
            "Export your Playwright storageState JSON (cookies + optional origins) for instagram.com only.",
            "Verify the cookies list includes non-empty 'sessionid', 'csrftoken', and 'ds_user_id' cookies.",
            "Paste or upload the JSON into Terminator's Import Session dialog.",
        ),
    ),
    PlatformSlug.FACEBOOK: PlatformSessionSpec(
        platform=PlatformSlug.FACEBOOK,
        display_name="Facebook",
        required_cookies=("c_user", "xs", "datr"),
        session_cookie_name="xs",
        registrable_domains=frozenset({"facebook.com"}),
        primary_domains=frozenset(
            {"facebook.com", ".facebook.com", "www.facebook.com", "web.facebook.com"}
        ),
        allowed_domains=frozenset(
            {"facebook.com", ".facebook.com", "www.facebook.com", "web.facebook.com"}
        ),
        allowed_origin_hosts=frozenset({"facebook.com", "www.facebook.com", "web.facebook.com"}),
        export_steps=(
            "Sign into https://www.facebook.com in your own browser on your own device.",
            "Export your Playwright storageState JSON (cookies + optional origins) for facebook.com only.",
            "Verify the cookies list includes non-empty 'c_user', 'xs', and 'datr' cookies.",
            "Paste or upload the JSON into Terminator's Import Session dialog.",
        ),
    ),
    PlatformSlug.REDDIT: PlatformSessionSpec(
        platform=PlatformSlug.REDDIT,
        display_name="Reddit",
        required_cookies=("reddit_session",),
        session_cookie_name="reddit_session",
        registrable_domains=frozenset({"reddit.com"}),
        primary_domains=frozenset(
            {"reddit.com", ".reddit.com", "www.reddit.com", "old.reddit.com"}
        ),
        allowed_domains=frozenset(
            {"reddit.com", ".reddit.com", "www.reddit.com", "old.reddit.com"}
        ),
        allowed_origin_hosts=frozenset({"reddit.com", "www.reddit.com", "old.reddit.com"}),
        export_steps=(
            "Sign into https://www.reddit.com in your own browser on your own device.",
            "Export your Playwright storageState JSON (cookies + optional origins) for reddit.com only.",
            "Verify the cookies list includes a non-empty 'reddit_session' cookie.",
            "Paste or upload the JSON into Terminator's Import Session dialog.",
        ),
    ),
}


def get_export_instructions(platform: PlatformSlug) -> SessionExportInstructionsRead:
    spec = PLATFORM_SESSION_SPECS[platform]
    return SessionExportInstructionsRead(
        platform=spec.platform,
        display_name=spec.display_name,
        required_cookies=list(spec.required_cookies),
        allowed_domains=sorted(spec.allowed_domains),
        steps=list(spec.export_steps),
    )


def list_export_instructions() -> list[SessionExportInstructionsRead]:
    return [
        get_export_instructions(slug)
        for slug in (
            PlatformSlug.TWITTER,
            PlatformSlug.INSTAGRAM,
            PlatformSlug.FACEBOOK,
            PlatformSlug.REDDIT,
        )
    ]


@dataclass(frozen=True)
class ValidatedSessionState:
    cookies: list[dict[str, Any]]
    origins: list[dict[str, Any]]
    soonest_cookie_expiry: datetime | None
    effective_expires_at: datetime
    expiry_source: str = "fallback_default"

    def to_storage_state_json(self) -> str:
        return json.dumps({"cookies": self.cookies, "origins": self.origins})


def validate_storage_state(
    platform: PlatformSlug,
    raw_state: dict[str, Any] | str,
    *,
    min_remaining_seconds: int = 600,
    session_ttl_hours: int = 24,
    max_cookie_ttl_days: int = 90,
    now: datetime | None = None,
) -> ValidatedSessionState:
    """Validate Playwright storageState JSON against exact domain, auth-cookie, and expiry rules."""
    spec = PLATFORM_SESSION_SPECS[platform]
    ref = now or datetime.now(UTC)

    if isinstance(raw_state, str):
        try:
            parsed = json.loads(raw_state)
        except json.JSONDecodeError as exc:
            raise SessionImportValidationError(
                f"Invalid storageState JSON: {exc.msg}"
            ) from exc
    elif isinstance(raw_state, dict):
        parsed = raw_state
    else:
        raise SessionImportValidationError("storageState must be a JSON object or string.")

    if not isinstance(parsed, dict) or not isinstance(parsed.get("cookies"), list):
        raise SessionImportValidationError(
            "storageState must be an object containing a 'cookies' array."
        )

    validated_cookies: list[dict[str, Any]] = []
    cookie_by_name: dict[str, dict[str, Any]] = {}
    for entry in parsed["cookies"]:
        if not isinstance(entry, dict):
            raise SessionImportValidationError("Each cookie entry must be an object.")
        name = str(entry.get("name", "")).strip()
        value = str(entry.get("value", "")).strip()
        domain = str(entry.get("domain", "")).strip().lower()
        if not name or not value or not domain:
            raise SessionImportValidationError(
                "Each cookie entry must include non-empty 'name', 'value', and 'domain'."
            )
        if domain not in spec.allowed_domains:
            raise SessionImportValidationError(
                f"Cookie domain '{domain}' is outside the allowed domains for {platform.value}."
            )
        normalized = dict(entry)
        normalized["name"] = name
        normalized["value"] = value
        normalized["domain"] = domain
        normalized.setdefault("path", "/")
        validated_cookies.append(normalized)
        cookie_by_name[name] = normalized

    missing_or_empty = [
        req for req in spec.required_cookies if not cookie_by_name.get(req, {}).get("value")
    ]
    if missing_or_empty:
        raise SessionImportValidationError(
            f"Missing required {platform.value} session cookie(s): {', '.join(missing_or_empty)}."
        )

    # Scope expiry calculation strictly to platform auth cookies (ignore tracking/analytics cookies).
    # Playwright writes expires=-1 for session cookies; treat <= 0 or non-finite as "no expiry".
    soonest_auth_expiry: datetime | None = None
    min_cutoff = ref + timedelta(seconds=min_remaining_seconds)
    for req_name in spec.required_cookies:
        raw_exp = cookie_by_name[req_name].get("expires")
        if raw_exp is None or raw_exp == -1:
            continue
        try:
            exp_ts = float(raw_exp)
        except (TypeError, ValueError) as exc:
            raise SessionImportValidationError(
                f"Cookie '{req_name}' has invalid 'expires' timestamp."
            ) from exc
        if not math.isfinite(exp_ts) or exp_ts <= 0:
            continue
        exp_dt = datetime.fromtimestamp(exp_ts, tz=UTC)
        if exp_dt <= min_cutoff:
            raise SessionImportValidationError(
                f"Required cookie '{req_name}' is expired or expires within 10 minutes."
            )
        if soonest_auth_expiry is None or exp_dt < soonest_auth_expiry:
            soonest_auth_expiry = exp_dt

    soonest_any_expiry: datetime | None = None
    if soonest_auth_expiry is None:
        for ck in validated_cookies:
            raw_exp = ck.get("expires")
            if raw_exp is None or raw_exp == -1:
                continue
            try:
                exp_ts = float(raw_exp)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(exp_ts) or exp_ts <= 0:
                continue
            exp_dt = datetime.fromtimestamp(exp_ts, tz=UTC)
            if exp_dt <= ref:
                continue
            if soonest_any_expiry is None or exp_dt < soonest_any_expiry:
                soonest_any_expiry = exp_dt

    raw_origins = parsed.get("origins", [])
    if not isinstance(raw_origins, list):
        raise SessionImportValidationError("storageState 'origins' must be a list when provided.")

    validated_origins: list[dict[str, Any]] = []
    for orig in raw_origins:
        if not isinstance(orig, dict) or not isinstance(orig.get("origin"), str):
            raise SessionImportValidationError("Each storageState origin entry must have an 'origin' string.")
        host = (urlparse(orig["origin"]).hostname or "").lower()
        if host not in spec.allowed_origin_hosts:
            raise SessionImportValidationError(
                f"Origin '{orig['origin']}' is outside allowed hosts for {platform.value}."
            )
        validated_origins.append(orig)

    max_cap = ref + timedelta(days=max(1, max_cookie_ttl_days))
    if soonest_auth_expiry is not None:
        soonest_expiry: datetime | None = soonest_auth_expiry
        effective_expires = min(soonest_auth_expiry, max_cap)
        expiry_source = "auth_cookie"
    elif soonest_any_expiry is not None:
        soonest_expiry = soonest_any_expiry
        effective_expires = min(soonest_any_expiry, max_cap)
        expiry_source = "any_cookie_fallback"
    else:
        soonest_expiry = None
        effective_expires = ref + timedelta(hours=session_ttl_hours)
        expiry_source = "fallback_default"
    return ValidatedSessionState(
        cookies=validated_cookies,
        origins=validated_origins,
        soonest_cookie_expiry=soonest_expiry,
        effective_expires_at=effective_expires,
        expiry_source=expiry_source,
    )


@dataclass(frozen=True)
class ResolvedSessionExpiry:
    """Computed session_expires_at and which source produced it."""

    expires_at: datetime
    source: Literal["session_cookie", "fallback_default"]
    cookie_name: str | None = None
    cookie_domain: str | None = None


# Anonymous visitor cookies that carry ZERO authentication meaning.
ANONYMOUS_VISITOR_COOKIES: frozenset[str] = frozenset(
    {"csrftoken", "datr", "mid", "ig_did", "wd", "dpr"}
)


def cookie_matches_domain(cookie_domain: str, domain_filter: str) -> bool:
    """Match a cookie domain against a registrable domain or subdomain filter, ignoring leading dots."""
    host = cookie_domain.strip().lower().lstrip(".")
    target = domain_filter.strip().lower().lstrip(".")
    if not host or not target:
        return False
    return host == target or host.endswith(f".{target}")


def cookie_matches_platform_domain(platform: PlatformSlug, cookie_domain: str) -> bool:
    """Return True when cookie_domain belongs to the platform's registrable domain or any subdomain."""
    spec = PLATFORM_SESSION_SPECS[platform]
    return any(cookie_matches_domain(cookie_domain, reg) for reg in spec.registrable_domains)


def has_valid_session_cookie(
    platform: PlatformSlug,
    cookies: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return (True, 'session_cookie_valid') iff the platform's primary session cookie exists and is unexpired."""
    spec = PLATFORM_SESSION_SPECS[platform]
    ref = now or datetime.now(UTC)
    saw_expired = False

    for cookie in cookies or []:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name", "")).strip()
        if not name or name.lower() in ANONYMOUS_VISITOR_COOKIES:
            continue
        if name.lower() != spec.session_cookie_name.lower():
            continue
        domain = str(cookie.get("domain", "")).strip().lower()
        if not cookie_matches_platform_domain(platform, domain):
            continue
        val = str(cookie.get("value", "")).strip()
        if not val:
            continue
        raw_exp = cookie.get("expires")
        if raw_exp is None or raw_exp == -1:
            return True, "session_cookie_valid"
        if isinstance(raw_exp, bool):
            continue
        try:
            exp_ts = float(raw_exp)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(exp_ts) or exp_ts <= 0:
            saw_expired = True
            continue
        if datetime.fromtimestamp(exp_ts, tz=UTC) <= ref:
            saw_expired = True
            continue
        return True, "session_cookie_valid"

    if saw_expired:
        return False, "session_cookie_expired"
    return False, "session_cookie_missing"


def resolve_session_expiry_from_cookies(
    platform: PlatformSlug,
    cookies: list[dict[str, Any]],
    *,
    fallback_days: int = 30,
    now: datetime | None = None,
) -> ResolvedSessionExpiry:
    """Derive session_expires_at from the primary-domain session cookie or a non-24h fallback."""
    spec = PLATFORM_SESSION_SPECS[platform]
    ref = now or datetime.now(UTC)

    # Fallback is configurable in days and enforced >= 2 days (never 24 hours).
    effective_fallback_days = max(2, int(fallback_days))

    for cookie in cookies or []:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name", "")).strip()
        if not name or name.lower() in ANONYMOUS_VISITOR_COOKIES:
            continue
        if name.lower() != spec.session_cookie_name.lower():
            continue
        domain = str(cookie.get("domain", "")).strip().lower()
        if not cookie_matches_platform_domain(platform, domain):
            continue
        raw_exp = cookie.get("expires")
        if raw_exp is None or isinstance(raw_exp, bool):
            continue
        try:
            exp_ts = float(raw_exp)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(exp_ts) or exp_ts <= 0:
            continue
        exp_dt = datetime.fromtimestamp(exp_ts, tz=UTC)
        if exp_dt <= ref:
            continue
        return ResolvedSessionExpiry(
            expires_at=exp_dt,
            source="session_cookie",
            cookie_name=name,
            cookie_domain=domain,
        )

    return ResolvedSessionExpiry(
        expires_at=ref + timedelta(days=effective_fallback_days),
        source="fallback_default",
        cookie_name=spec.session_cookie_name,
        cookie_domain=None,
    )


def encode_persistent_profile_state(
    profile_path: str,
    *,
    expiry_source: str | None = None,
    verified_at: datetime | None = None,
) -> str:
    """Serialize persistent Chrome profile metadata for Fernet encryption in credential_vault."""
    payload: dict[str, Any] = {"mode": "persistent_profile", "profile_path": str(profile_path)}
    if expiry_source:
        payload["expiry_source"] = expiry_source
    if verified_at is not None:
        payload["verified_at"] = verified_at.isoformat()
    return json.dumps(payload)


class VaultConnectionState(StrEnum):
    CONNECTED = "connected"
    NOT_CONNECTED = "not_connected"
    EXPIRED = "expired"
    PROFILE_MISSING = "profile_missing"
    CORRUPT_CIPHERTEXT = "corrupt_ciphertext"
    ENCRYPTION_KEY_MISSING = "encryption_key_missing"


def get_vault_connection_state(
    repo: TerminatorRepository,
    user_id: UUID,
    platform: PlatformSlug,
    *,
    encryptor: TokenEncryptor | None = None,
    now: datetime | None = None,
) -> VaultConnectionState:
    """Return authoritative vault connection state, distinguishing corrupt ciphertext from missing."""
    vault_row = repo.get_vault_status(user_id, platform)
    if vault_row is None or vault_row.status != "active":
        return VaultConnectionState.NOT_CONNECTED

    check_time = now or datetime.now(UTC)
    exp = vault_row.session_expires_at
    if exp is not None:
        exp_utc = exp.replace(tzinfo=UTC) if exp.tzinfo is None else exp
        if exp_utc <= check_time:
            return VaultConnectionState.EXPIRED

    ct = repo.get_session_ciphertext(user_id, platform)
    if ct is None or not ct[1]:
        return VaultConnectionState.NOT_CONNECTED

    if encryptor is None:
        return VaultConnectionState.ENCRYPTION_KEY_MISSING

    plaintext = ""
    try:
        plaintext = encryptor.decrypt(ct[1])
        parsed = json.loads(plaintext)
    except (TokenEncryptionError, ValueError, json.JSONDecodeError, TypeError):
        return VaultConnectionState.CORRUPT_CIPHERTEXT
    finally:
        plaintext = ""
        del plaintext

    if not isinstance(parsed, dict):
        return VaultConnectionState.CORRUPT_CIPHERTEXT
    if parsed.get("mode") == "persistent_profile":
        raw_path = str(parsed.get("profile_path") or vault_row.profile_path or "").strip()
        if not raw_path:
            return VaultConnectionState.NOT_CONNECTED
        profile_path = Path(raw_path)
        enc_archive = profile_path.with_name(f"{profile_path.name}.enc")
        if profile_path.is_dir() or enc_archive.is_file():
            return VaultConnectionState.CONNECTED
        return VaultConnectionState.PROFILE_MISSING
    cookies = parsed.get("cookies")
    return (
        VaultConnectionState.CONNECTED
        if isinstance(cookies, list)
        else VaultConnectionState.CORRUPT_CIPHERTEXT
    )


def is_platform_connected(
    repo: TerminatorRepository,
    user_id: UUID,
    platform: PlatformSlug,
    *,
    encryptor: TokenEncryptor | None = None,
    now: datetime | None = None,
) -> bool:
    """Single source of truth for whether a platform has an active, decryptable credential_vault session."""
    return (
        get_vault_connection_state(
            repo,
            user_id,
            platform,
            encryptor=encryptor,
            now=now,
        )
        == VaultConnectionState.CONNECTED
    )


@dataclass(frozen=True)
class RunModeDecision:
    """Authoritative live-vs-simulated decision with named condition status."""

    mode: Literal["live", "simulated"]
    reason: str
    global_simulation_off: bool
    platform_opted_in: bool
    vault_connected: bool
    needs_setup: bool = False

    @property
    def is_live(self) -> bool:
        return self.mode == "live"


def resolve_run_mode(
    user_id: UUID,
    platform: PlatformSlug,
    *,
    repo: TerminatorRepository,
    global_simulation: bool,
    live_platforms: Iterable[str | PlatformSlug] = (),
    encryptor: TokenEncryptor | None = None,
    now: datetime | None = None,
) -> RunModeDecision:
    """Single implementation resolving whether (user_id, platform) runs live or simulated.

    Returns live ONLY when all three hold:
      1. global simulation is off (`not global_simulation`)
      2. `platform` is opted into live mode (`live_platforms`)
      3. an active connected session exists in `credential_vault`
    Otherwise returns simulated with `reason` naming the first failing condition.
    """
    global_simulation_off = not bool(global_simulation)
    opted_set = {
        p.value if isinstance(p, PlatformSlug) else str(p).strip().lower()
        for p in live_platforms
    }
    platform_opted_in = platform.value in opted_set
    vault_connected = is_platform_connected(
        repo,
        user_id,
        platform,
        encryptor=encryptor,
        now=now,
    )

    if not global_simulation_off:
        return RunModeDecision(
            mode="simulated",
            reason="global_simulation_on: Simulation Sandbox Mode is enabled",
            global_simulation_off=global_simulation_off,
            platform_opted_in=platform_opted_in,
            vault_connected=vault_connected,
        )
    if not platform_opted_in:
        return RunModeDecision(
            mode="simulated",
            reason=f"live_opt_in_missing: '{platform.value}' is not opted into live mode",
            global_simulation_off=global_simulation_off,
            platform_opted_in=platform_opted_in,
            vault_connected=vault_connected,
            needs_setup=True,
        )
    if not vault_connected:
        return RunModeDecision(
            mode="simulated",
            reason=f"vault_session_missing: no active session in credential_vault for '{platform.value}'",
            global_simulation_off=global_simulation_off,
            platform_opted_in=platform_opted_in,
            vault_connected=vault_connected,
        )
    return RunModeDecision(
        mode="live",
        reason=(
            f"live_authorized: global simulation off, '{platform.value}' opted in, "
            "and active credential_vault session verified"
        ),
        global_simulation_off=global_simulation_off,
        platform_opted_in=platform_opted_in,
        vault_connected=vault_connected,
    )


@dataclass(frozen=True)
class SessionStateHandle:
    """Opaque session vault reference containing zero cookies or secrets."""

    vault_id: UUID
    user_id: UUID
    platform: PlatformSlug
    expires_at: datetime | None = None
    mode: str = "storage_state"
    profile_path: str | None = None

    def __repr__(self) -> str:
        return f"SessionStateHandle(vault_id={self.vault_id}, platform={self.platform.value})"

    __str__ = __repr__


class CredentialProvider:
    """Session-only Vault boundary: resolve_session_state() + hydrate_context() only.

    No password login, no fill(), and no secret string returns exist anywhere.
    """

    def __init__(self, *, repo: TerminatorRepository, encryptor: TokenEncryptor) -> None:
        self._repo = repo
        self._encryptor = encryptor
        self._handles: dict[UUID, tuple[UUID, PlatformSlug]] = {}

    def resolve_session_state(self, user_id: UUID, platform: PlatformSlug) -> SessionStateHandle:
        """Resolve an opaque handle for a vault session (persistent profile or storageState)."""
        ct = self._repo.get_session_ciphertext(user_id, platform)
        if ct is None:
            raise VaultNotFoundError(
                f"No active imported session in vault for {platform.value}."
            )
        vault_id, enc_state, exp_at = ct
        if exp_at is not None and exp_at <= datetime.now(UTC):
            raise VaultNotFoundError(
                f"Imported session for {platform.value} has expired. Re-import a fresh session."
            )
        mode = "storage_state"
        profile_path: str | None = None
        if enc_state:
            plaintext = self._encryptor.decrypt(enc_state)
            try:
                parsed = json.loads(plaintext)
                if isinstance(parsed, dict) and parsed.get("mode") == "persistent_profile":
                    mode = "persistent_profile"
                    raw_path = parsed.get("profile_path")
                    profile_path = str(raw_path) if raw_path else None
            except json.JSONDecodeError:
                pass
            finally:
                plaintext = ""
                del plaintext
        self._handles[vault_id] = (user_id, platform)
        return SessionStateHandle(
            vault_id=vault_id,
            user_id=user_id,
            platform=platform,
            expires_at=exp_at,
            mode=mode,
            profile_path=profile_path,
        )

    async def hydrate_context(self, handle: SessionStateHandle, page: Any) -> None:
        """Decrypt storageState strictly in local scope, inject into browser context, and discard."""
        if handle.mode == "persistent_profile":
            # Persistent Chrome profile already stores authenticated cookies on disk.
            return
        ct = self._repo.get_session_ciphertext(handle.user_id, handle.platform)
        if ct is None:
            raise VaultNotFoundError(
                f"Imported session missing or disabled for {handle.platform.value}."
            )
        _, enc_state, _ = ct
        plaintext_json = self._encryptor.decrypt(enc_state)
        state_obj: dict[str, Any] = {}
        try:
            state_obj = json.loads(plaintext_json)
            if state_obj.get("mode") == "persistent_profile":
                return
            cookies = state_obj.get("cookies", [])
            origins = state_obj.get("origins", [])
            if hasattr(page, "hydrate_session"):
                await page.hydrate_session(cookies, origins)
        finally:
            plaintext_json = ""
            state_obj.clear()
            del plaintext_json
            del state_obj

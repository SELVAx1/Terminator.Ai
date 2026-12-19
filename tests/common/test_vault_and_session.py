"""Unit tests for session-import CredentialProvider, tmpfs SessionManager, block ladder, redaction, and budgets."""

import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.redaction import capture_safe_screenshot
from backend.integrations.social_media.browser.selectors import TWITTER_SELECTORS
from backend.integrations.social_media.browser.selectors.base import (
    MUTATION_RATE_LIMIT_INTERVAL_SECONDS,
)
from backend.integrations.social_media.browser.session_manager import (
    SessionBlockedError,
    SessionBudgetExceededError,
    SessionManager,
)
from backend.schemas.domain import PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.sanitization import redact_secrets, sanitize_challenge_url
from backend.security.vault import (
    CredentialProvider,
    SessionImportValidationError,
    VaultNotFoundError,
    validate_storage_state,
)


class _DummyPage:
    def __init__(self) -> None:
        self.hydrated_cookies: list[dict] = []
        self.hydrated_origins: list[dict] = []

    async def hydrate_session(self, cookies: list[dict], origins: list[dict]) -> None:
        self.hydrated_cookies = list(cookies)
        self.hydrated_origins = list(origins)


def _valid_x_storage_state(*, expiry_offset_seconds: int = 3600 * 48) -> dict:
    exp = int((datetime.now(UTC) + timedelta(seconds=expiry_offset_seconds)).timestamp())
    return {
        "cookies": [
            {
                "name": "auth_token",
                "value": "Sup3rS3cretCookieToken!",
                "domain": ".x.com",
                "path": "/",
                "expires": exp,
            },
            {
                "name": "ct0",
                "value": "CsrfTokenVal!",
                "domain": ".x.com",
                "path": "/",
                "expires": exp + 7200,
            },
            {
                "name": "twid",
                "value": "u=123456",
                "domain": ".x.com",
                "path": "/",
                "expires": exp + 7200,
            },
        ],
        "origins": [
            {
                "origin": "https://x.com",
                "localStorage": [{"name": "prefs", "value": "dark"}],
            }
        ],
    }


def test_storage_state_validation_allowlist_cookies_and_ttl():
    now = datetime.now(UTC)
    valid = _valid_x_storage_state(expiry_offset_seconds=7200)  # 2h
    res = validate_storage_state(
        PlatformSlug.TWITTER, valid, min_remaining_seconds=600, session_ttl_hours=24, now=now
    )
    assert len(res.cookies) == 3
    assert len(res.origins) == 1
    assert res.effective_expires_at <= now + timedelta(seconds=7205)
    assert res.expiry_source == "auth_cookie"

    # A 30-day auth cookie MUST NOT be truncated to 24h (regression test for Item 7)
    thirty_days = 30 * 86400
    long_state = _valid_x_storage_state(expiry_offset_seconds=thirty_days)
    # Add a 5-minute analytics cookie (must NOT shorten the session) and a -1 session cookie
    long_state["cookies"].append(
        {
            "name": "_ga_analytics",
            "value": "track",
            "domain": ".x.com",
            "path": "/",
            "expires": (now + timedelta(minutes=5)).timestamp(),
        }
    )
    long_state["cookies"].append(
        {
            "name": "session_flag",
            "value": "1",
            "domain": ".x.com",
            "path": "/",
            "expires": -1,
        }
    )
    res_long = validate_storage_state(
        PlatformSlug.TWITTER,
        long_state,
        min_remaining_seconds=600,
        session_ttl_hours=24,
        max_cookie_ttl_days=90,
        now=now,
    )
    assert res_long.expiry_source == "auth_cookie"
    assert now + timedelta(days=29, hours=23) <= res_long.effective_expires_at <= now + timedelta(days=30, seconds=5)

    # A 365-day auth cookie is capped at max_cookie_ttl_days (90d)
    res_capped = validate_storage_state(
        PlatformSlug.TWITTER,
        _valid_x_storage_state(expiry_offset_seconds=365 * 86400),
        session_ttl_hours=24,
        max_cookie_ttl_days=90,
        now=now,
    )
    assert res_capped.effective_expires_at <= now + timedelta(days=90, seconds=5)
    assert res_capped.effective_expires_at >= now + timedelta(days=89, hours=23)

    # Auth cookies all having expires=-1 fall back to session_ttl_hours
    session_only = _valid_x_storage_state(expiry_offset_seconds=0)
    for c in session_only["cookies"]:
        c["expires"] = -1
    res_fb = validate_storage_state(
        PlatformSlug.TWITTER,
        session_only,
        session_ttl_hours=24,
        now=now,
    )
    assert res_fb.expiry_source == "fallback_default"
    assert now + timedelta(hours=23, minutes=59) <= res_fb.effective_expires_at <= now + timedelta(hours=24, seconds=5)

    # An auth cookie already expired in the past is rejected at import
    expired_state = _valid_x_storage_state(expiry_offset_seconds=-3600)
    with pytest.raises(SessionImportValidationError, match="expired"):
        validate_storage_state(PlatformSlug.TWITTER, expired_state, now=now)

    # Disallowed domain fails cleanly
    bad_domain = {
        "cookies": [
            {"name": "auth_token", "value": "a", "domain": ".evil.com"},
            {"name": "ct0", "value": "b", "domain": ".x.com"},
        ],
        "origins": [],
    }
    with pytest.raises(SessionImportValidationError, match="allowed domains"):
        validate_storage_state(PlatformSlug.TWITTER, bad_domain, now=now)

    # Missing required cookie fails cleanly
    missing_cookie = {
        "cookies": [{"name": "auth_token", "value": "a", "domain": ".x.com"}],
        "origins": [],
    }
    with pytest.raises(SessionImportValidationError, match="ct0"):
        validate_storage_state(PlatformSlug.TWITTER, missing_cookie, now=now)

    # Expiring within 10 minutes is rejected
    expiring_soon = _valid_x_storage_state(expiry_offset_seconds=300)
    with pytest.raises(SessionImportValidationError, match="within 10 minutes"):
        validate_storage_state(PlatformSlug.TWITTER, expiring_soon, now=now)


async def test_credential_provider_session_import_and_opaque_handle():
    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    provider = CredentialProvider(repo=repo, encryptor=encryptor)
    assert not hasattr(provider, "fill")
    assert not hasattr(TWITTER_SELECTORS, "pause_min_seconds")
    assert MUTATION_RATE_LIMIT_INTERVAL_SECONDS == 30.0
    assert TWITTER_SELECTORS.rate_limit_interval_seconds == MUTATION_RATE_LIMIT_INTERVAL_SECONDS

    user_id = uuid4()
    with pytest.raises(VaultNotFoundError):
        provider.resolve_session_state(user_id, PlatformSlug.TWITTER)

    raw_state = _valid_x_storage_state()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=encryptor.encrypt(json.dumps(raw_state)),
        session_expires_at=datetime.now(UTC) + timedelta(hours=12),
    )

    handle = provider.resolve_session_state(user_id, PlatformSlug.TWITTER)
    assert "Sup3rS3cretCookieToken!" not in repr(handle)
    assert "CsrfTokenVal!" not in repr(handle)

    page = _DummyPage()
    await provider.hydrate_context(handle, page)
    assert len(page.hydrated_cookies) == 3
    assert page.hydrated_cookies[0]["value"] == "Sup3rS3cretCookieToken!"
    assert len(page.hydrated_origins) == 1


def test_session_manager_startup_sweep_crash_wipe_teardown_and_budget():
    repo = InMemoryRepository()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "profiles"
        orphan = root / "u_deadbeef_p_twitter"
        orphan.mkdir(parents=True)
        (orphan / "cookies.db").write_text("stale", encoding="utf-8")

        mgr = SessionManager(
            repo=repo,
            profile_root=root,
            max_actions_per_session=40,
            daily_cap_per_account=45,
        )
        # Startup sweep wipes orphaned directories
        assert not orphan.exists()

        user_id = uuid4()
        encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
        repo.upsert_session_vault(
            user_id=user_id,
            platform_slug=PlatformSlug.TWITTER,
            encrypted_session_state=encryptor.encrypt(json.dumps(_valid_x_storage_state())),
        )

        # Crash inside ephemeral_profile wipes directory
        with pytest.raises(RuntimeError), mgr.ephemeral_profile(user_id, PlatformSlug.TWITTER) as prof_path:
            assert prof_path.exists()
            raise RuntimeError("Simulated crash")
        assert not mgr.profile_path(user_id, PlatformSlug.TWITTER).exists()

        # Teardown after session allocation leaves no profile directory or cookie material on disk
        alloc_dir = mgr.allocate_profile_dir(user_id, PlatformSlug.TWITTER)
        cookie_file = alloc_dir / "NetworkCookies"
        cookie_file.write_text("Sup3rS3cretCookieToken!", encoding="utf-8")
        assert cookie_file.exists()
        mgr.destroy_session(user_id, PlatformSlug.TWITTER)
        repo.delete_vault_login(user_id, PlatformSlug.TWITTER)
        assert not alloc_dir.exists()
        assert list(root.rglob("*")) == []

        # Re-add vault and check max 40 destructive actions per session enforced
        repo.upsert_session_vault(
            user_id=user_id,
            platform_slug=PlatformSlug.TWITTER,
            encrypted_session_state=encryptor.encrypt(json.dumps(_valid_x_storage_state())),
        )
        for _ in range(40):
            mgr.check_and_consume_action_budget(user_id, PlatformSlug.TWITTER)
        with pytest.raises(SessionBudgetExceededError):
            mgr.check_and_consume_action_budget(user_id, PlatformSlug.TWITTER)


def test_block_state_machine_escalating_cooldown_and_reset():
    repo = InMemoryRepository()
    with tempfile.TemporaryDirectory() as tmp:
        mgr = SessionManager(repo=repo, profile_root=Path(tmp))
        user_id = uuid4()
        t0 = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)

        # 1st block -> 24h cooldown
        s1 = mgr.mark_blocked(
            user_id, PlatformSlug.TWITTER, reason="rate limit", block_type="soft_block", now=t0
        )
        assert s1.session_status == "blocked"
        assert s1.consecutive_blocks == 1
        assert s1.cooldown_until == t0 + timedelta(hours=24)

        # Pre-run guard raises SessionBlockedError while cooldown is in future
        with pytest.raises(SessionBlockedError):
            mgr.assert_not_blocked(user_id, PlatformSlug.TWITTER, now=t0 + timedelta(hours=12))

        # 2nd block -> 72h cooldown
        t1 = t0 + timedelta(hours=25)
        s2 = mgr.mark_blocked(
            user_id, PlatformSlug.TWITTER, reason="action blocked", block_type="hard_block", now=t1
        )
        assert s2.consecutive_blocks == 2
        assert s2.cooldown_until == t1 + timedelta(hours=72)

        # 3rd block -> 7d (168h) cooldown
        t2 = t1 + timedelta(hours=73)
        s3 = mgr.mark_blocked(
            user_id, PlatformSlug.TWITTER, reason="action blocked", block_type="hard_block", now=t2
        )
        assert s3.consecutive_blocks == 3
        assert s3.cooldown_until == t2 + timedelta(hours=168)

        # Passing cooldown alone allows running, without resetting consecutive_blocks prematurely
        mgr.assert_not_blocked(user_id, PlatformSlug.TWITTER, now=t2 + timedelta(hours=169))
        assert repo.get_browser_session(user_id, PlatformSlug.TWITTER).consecutive_blocks == 3

        # Immutable audit events written for each block
        block_audits = [a for a in repo.audit_logs if a["action"] == "session.blocked_by_platform"]
        assert len(block_audits) == 3

        # Clean post-cooldown run with zero blocks resets consecutive_blocks
        clean = mgr.mark_clean_run_completed(user_id, PlatformSlug.TWITTER)
        assert clean.consecutive_blocks == 0
        assert clean.session_status == "active"


async def test_redaction_and_login_screenshot_suppression():
    assert redact_secrets("Error login password=MySecret99 otp=123456") == (
        "Error login password=[REDACTED] otp=[REDACTED]"
    )
    assert sanitize_challenge_url("https://x.com/account/login_challenge?code=9999&tok=abc") == (
        "https://x.com/account/login_challenge"
    )
    page = _DummyPage()
    # Unmaskable auth page drops screenshot completely
    assert await capture_safe_screenshot(page, is_auth_or_challenge_page=True) is None

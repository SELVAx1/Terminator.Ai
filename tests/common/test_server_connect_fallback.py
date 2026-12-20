"""Tests for Item 4: headless server 501 fallback, capability flag, lock safety, and import parity."""

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api.deps import (
    get_connector_registry,
    get_repository,
    get_session_manager,
    get_settings,
)
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.main import create_app
from backend.schemas.domain import ContentType, MatchClassification, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from backend.services.classification_service import match_user_identity


def _make_auth_header(user_id, secret: str) -> dict[str, str]:
    now = int(time.time())
    token = jwt.encode(
        {
            "sub": str(user_id),
            "email": "user@example.com",
            "aud": "authenticated",
            "exp": now + 3600,
        },
        secret,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


class _HeadlessProbePage:
    def __init__(self, profile_dir: Path, *, handle: str | None = None) -> None:
        self._profile_dir = profile_dir
        self.url = INSTAGRAM_SELECTORS.home_url
        self._handle = handle
        self.cookies: list[dict] = []
        self.logged_in = False

    async def hydrate_session(self, cookies: list[dict], origins: list[dict]) -> None:
        _ = origins
        self.cookies = list(cookies)
        if any(c.get("name") == "sessionid" for c in cookies):
            self.logged_in = True

    async def get_context_cookies(self) -> list[dict]:
        return list(self.cookies)

    async def goto(self, url: str) -> None:
        self.url = url

    async def refresh_url(self) -> str:
        return self.url

    async def has_selector(self, selector: str) -> bool:
        return self.logged_in and selector == INSTAGRAM_SELECTORS.authenticated_indicator

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        _ = selector
        return self._handle

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        return [
            DiscoveredItem(
                external_item_id="ig-imp-1",
                content_type=ContentType.POST,
                source_url="https://www.instagram.com/p/imp1/",
                text_content="Imported session feed post",
                author_handle="someone_else",
            )
        ][:max_items]

    async def close(self) -> None:
        return None


def _build_app(
    tmp_path: Path,
    *,
    headless: bool,
    visible_factory=None,
    page_factory=None,
):
    secret = "test-jwt-secret-item4-minimum-32-bytes"
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=fernet_key,
        browser_headless=headless,
        agent_framework="google_adk",
    )
    repo = InMemoryRepository()
    encryptor = TokenEncryptor(fernet_key)
    sess_mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        encryptor=encryptor,
        page_factory=page_factory,
        visible_page_factory=visible_factory,
    )
    registry = SocialConnectorRegistry()
    registry.register(
        BrowserSessionConnector(
            selectors=INSTAGRAM_SELECTORS,
            credential_provider=CredentialProvider(repo=repo, encryptor=encryptor),
            session_manager=sess_mgr,
        )
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_session_manager] = lambda: sess_mgr
    app.dependency_overrides[get_connector_registry] = lambda: registry
    return app, repo, sess_mgr, registry, secret


def test_health_exposes_interactive_browser_available(tmp_path: Path):
    app_headless, *_ = _build_app(
        tmp_path / "h1",
        headless=True,
        visible_factory=None,
        page_factory=lambda p: _HeadlessProbePage(p),
    )
    data_h = TestClient(app_headless).get("/api/v1/health").json()
    assert data_h["interactive_browser_available"] is False

    app_desktop, *_ = _build_app(
        tmp_path / "h2",
        headless=False,
        visible_factory=lambda p: _HeadlessProbePage(p),
        page_factory=lambda p: _HeadlessProbePage(p),
    )
    data_d = TestClient(app_desktop).get("/api/v1/health").json()
    assert data_d["interactive_browser_available"] is True


def test_connect_session_headless_returns_501_and_releases_lock(tmp_path: Path):
    from backend.schemas.domain import VaultErrorCode

    app, _repo, sess_mgr, _reg, secret = _build_app(
        tmp_path,
        headless=True,
        visible_factory=lambda p: _HeadlessProbePage(p),
        page_factory=lambda p: _HeadlessProbePage(p),
    )
    user_id = uuid4()
    resp = TestClient(app).post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=_make_auth_header(user_id, secret),
        json={"vault_consent_accepted": True},
    )
    assert resp.status_code == 501
    body = resp.json()
    assert body["error_code"] == VaultErrorCode.INTERACTIVE_BROWSER_UNAVAILABLE.value
    assert "/api/v1/accounts/vault/instagram/import-session" in body["fallback_endpoint"]

    # Confirm no lock is held so import path can use the profile immediately
    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    lock = sess_mgr.acquire_profile_lock(pdir)
    lock.release()


def test_connect_session_launch_failure_maps_to_501_and_releases_lock(tmp_path: Path):
    from backend.schemas.domain import VaultErrorCode

    def _boom_factory(_p: Path):
        raise RuntimeError("Missing X server / display unavailable")

    app, _repo, sess_mgr, _reg, secret = _build_app(
        tmp_path,
        headless=False,
        visible_factory=_boom_factory,
        page_factory=lambda p: _HeadlessProbePage(p),
    )
    user_id = uuid4()
    resp = TestClient(app).post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=_make_auth_header(user_id, secret),
        json={"vault_consent_accepted": True},
    )
    assert resp.status_code == 501
    assert resp.json()["error_code"] == VaultErrorCode.INTERACTIVE_BROWSER_UNAVAILABLE.value

    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    lock = sess_mgr.acquire_profile_lock(pdir)
    lock.release()


@pytest.mark.asyncio
async def test_import_session_works_headless_and_unreadable_handle_fails_closed(tmp_path: Path):
    app, repo, _sess_mgr, reg, secret = _build_app(
        tmp_path,
        headless=True,
        visible_factory=None,
        page_factory=lambda p: _HeadlessProbePage(p, handle=None),
    )
    user_id = uuid4()
    exp_ts = (datetime.now(UTC) + timedelta(days=30)).timestamp()
    resp = TestClient(app).post(
        "/api/v1/accounts/vault/instagram/import-session",
        headers=_make_auth_header(user_id, secret),
        json={
            "vault_consent_accepted": True,
            "storage_state": {
                "cookies": [
                    {
                        "name": "sessionid",
                        "value": "ig_srv_sess_val_123",
                        "domain": ".instagram.com",
                        "path": "/",
                        "expires": exp_ts,
                    },
                    {
                        "name": "csrftoken",
                        "value": "ig_csrf_123",
                        "domain": ".instagram.com",
                        "path": "/",
                        "expires": exp_ts,
                    },
                    {
                        "name": "ds_user_id",
                        "value": "99887766",
                        "domain": ".instagram.com",
                        "path": "/",
                        "expires": exp_ts,
                    },
                ],
                "origins": [],
            },
        },
    )
    assert resp.status_code == 201
    row = resp.json()
    assert row["status"] == "active"
    assert row["session_expires_at"] is not None
    assert row["last_verified_at"] is not None

    # Discovery must fail closed when the authenticated handle cannot be resolved
    from backend.integrations.social_media.browser.connector import BrowserChallengeError

    connector = reg.get(PlatformSlug.INSTAGRAM)
    assert connector is not None
    with pytest.raises(BrowserChallengeError) as exc_info:
        await connector.discover_content(user_id=user_id, max_items=10)
    assert "handle" in str(exc_info.value).lower()

    # Defense-in-depth: classification layer also fails closed to REQUIRES_USER_REVIEW
    plat = repo.get_platform_by_slug(PlatformSlug.INSTAGRAM)
    assert plat is not None
    from backend.integrations.social_media.base import DiscoveredItem
    from backend.schemas.domain import ContentType

    sample_item = DiscoveredItem(
        external_item_id="ig-1",
        content_type=ContentType.POST,
        source_url="https://www.instagram.com/p/ABC/",
        text_content="Unscoped item",
        author_handle=None,
        metadata={"from_authenticated_feed": True, "authenticated_session_handle": None},
    )
    cls, score, signals = match_user_identity(
        item=sample_item,
        identity_profiles=[],
        vault_accounts=repo.list_vault_statuses(user_id),
        platform_id=plat.id,
        platform=PlatformSlug.INSTAGRAM,
    )
    assert cls == MatchClassification.REQUIRES_USER_REVIEW
    assert 0.35 <= score <= 0.45
    assert "authenticated_handle_missing" in signals


def test_vault_error_code_shared_with_frontend_types():
    from backend.schemas.domain import VaultErrorCode

    ts = Path("frontend/src/types/terminator.ts").read_text(encoding="utf-8")
    assert VaultErrorCode.INTERACTIVE_BROWSER_UNAVAILABLE.value in ts
    assert "interactive_browser_available" in ts
    _ = os

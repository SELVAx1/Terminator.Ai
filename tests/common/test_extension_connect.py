"""Tests for Chrome MV3 extension connect-code flow, CORS, validation reuse, and manifest hygiene."""

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api.deps import (
    get_connector_registry,
    get_repository,
    get_session_manager,
    get_settings,
    get_token_encryptor,
)
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.main import create_app
from backend.schemas.domain import PlatformSlug
from backend.security.encryption import TokenEncryptor, sha256_text


class _ProbeFakePage:
    def __init__(self, *, logged_in: bool = True) -> None:
        self.logged_in = logged_in
        self.hydrated_cookies: list[dict] = []

    async def hydrate_session(self, cookies: list[dict], _origins: list[dict]) -> None:
        self.hydrated_cookies = list(cookies)

    async def goto(self, _url: str) -> None:
        return None

    async def has_selector(self, selector: str) -> bool:
        return self.logged_in and selector == INSTAGRAM_SELECTORS.authenticated_indicator

    async def close(self) -> None:
        return None


def _build_app(tmp_path: Path, *, ext_origin: str = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"):
    secret = "test-jwt-secret-ext-connect-32bytes!"
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=fernet_key,
        extension_cors_origins=ext_origin,
    )
    repo = InMemoryRepository()
    enc = TokenEncryptor(fernet_key)
    fake_page = _ProbeFakePage(logged_in=True)
    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=lambda _d: fake_page)
    registry = SocialConnectorRegistry()

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_token_encryptor] = lambda: enc
    app.dependency_overrides[get_session_manager] = lambda: mgr
    app.dependency_overrides[get_connector_registry] = lambda: registry

    user_id = uuid4()
    token = jwt.encode(
        {
            "sub": str(user_id),
            "email": "ext@example.com",
            "aud": "authenticated",
            "exp": int(time.time()) + 3600,
        },
        secret,
        algorithm="HS256",
    )
    headers = {"Authorization": f"Bearer {token}"}
    return TestClient(app), repo, fake_page, user_id, headers, ext_origin


def _valid_ig_state() -> dict:
    future_exp = (datetime.now(UTC) + timedelta(days=30)).timestamp()
    return {
        "cookies": [
            {
                "name": "sessionid",
                "value": "EXT_SECRET_SESSIONID_123",
                "domain": ".instagram.com",
                "path": "/",
                "expires": future_exp,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            },
            {
                "name": "csrftoken",
                "value": "EXT_SECRET_CSRF_456",
                "domain": ".instagram.com",
                "path": "/",
                "expires": future_exp,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            },
            {
                "name": "ds_user_id",
                "value": "123456789",
                "domain": ".instagram.com",
                "path": "/",
                "expires": future_exp,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            },
        ],
        "origins": [],
    }


def test_extension_code_single_use_and_valid_import_reaches_vault(tmp_path: Path, caplog):
    caplog.set_level(logging.DEBUG)
    client, repo, fake_page, user_id, headers, _ext_origin = _build_app(tmp_path)

    issue = client.post(
        "/api/v1/accounts/vault/instagram/connect-code",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert issue.status_code == 201
    body = issue.json()
    code = body["code"]
    assert body["platform"] == "instagram"
    expires_at = datetime.fromisoformat(body["expires_at"])
    ttl_sec = (expires_at - datetime.now(UTC)).total_seconds()
    assert 240 <= ttl_sec <= 305

    # Raw code must NEVER be stored in DB — only SHA-256 hash
    assert code not in json.dumps(repo.extension_connect_codes, default=str)
    norm_hash = sha256_text(code.replace("-", "").upper())
    assert norm_hash in repo.extension_connect_codes

    # First redemption succeeds, runs validation + health probe, and stores encrypted session
    imp = client.post(
        "/api/v1/accounts/vault/instagram/import-from-extension",
        json={"code": code, "storage_state": _valid_ig_state()},
    )
    assert imp.status_code == 201
    assert imp.json()["platform_slug"] == "instagram"
    assert imp.json()["status"] == "active"
    assert len(fake_page.hydrated_cookies) == 3
    assert "EXT_SECRET_SESSIONID_123" not in imp.text
    assert "EXT_SECRET_SESSIONID_123" not in caplog.text
    assert code not in caplog.text

    # Reusing the same code must fail with clear message
    reuse = client.post(
        "/api/v1/accounts/vault/instagram/import-from-extension",
        json={"code": code, "storage_state": _valid_ig_state()},
    )
    assert reuse.status_code == 403
    assert "already been used" in reuse.json()["detail"].lower()

    # Vault row belongs to the user who minted the code
    assert repo.get_vault_status(user_id, PlatformSlug.INSTAGRAM) is not None


def test_extension_code_expired_and_wrong_platform_rejected(tmp_path: Path):
    client, repo, _fake_page, user_id, headers, _ext_origin = _build_app(tmp_path)

    # 1. Wrong platform code
    ig_issue = client.post(
        "/api/v1/accounts/vault/instagram/connect-code",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert ig_issue.status_code == 201
    ig_code = ig_issue.json()["code"]

    wrong_plat = client.post(
        "/api/v1/accounts/vault/twitter/import-from-extension",
        json={"code": ig_code, "storage_state": _valid_ig_state()},
    )
    assert wrong_plat.status_code == 403
    assert "different platform" in wrong_plat.json()["detail"].lower()

    # 2. Expired code
    expired_code = "DEAD-BEEF-CAFE-BABE"
    repo.create_extension_connect_code(
        code_hash=sha256_text(expired_code.replace("-", "")),
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        expires_at=datetime.now(UTC) - timedelta(seconds=10),
    )
    exp_resp = client.post(
        "/api/v1/accounts/vault/instagram/import-from-extension",
        json={"code": expired_code, "storage_state": _valid_ig_state()},
    )
    assert exp_resp.status_code == 403
    assert "expired" in exp_resp.json()["detail"].lower()


def test_extension_import_reuses_storage_state_validation(tmp_path: Path):
    client, repo, _fake_page, user_id, headers, _ext_origin = _build_app(tmp_path)

    issue = client.post(
        "/api/v1/accounts/vault/instagram/connect-code",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    code = issue.json()["code"]

    bad_resp = client.post(
        "/api/v1/accounts/vault/instagram/import-from-extension",
        json={"code": code, "storage_state": {"cookies": [], "origins": []}},
    )
    assert bad_resp.status_code == 422
    assert repo.get_vault_status(user_id, PlatformSlug.INSTAGRAM) is None


def test_extension_cors_allows_configured_extension_origin_without_credentials(tmp_path: Path):
    client, _repo, _fake_page, _user_id, _headers, ext_origin = _build_app(tmp_path)

    preflight_ok = client.options(
        "/api/v1/accounts/vault/instagram/import-from-extension",
        headers={
            "Origin": ext_origin,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight_ok.status_code == 204
    assert preflight_ok.headers.get("access-control-allow-origin") == ext_origin
    assert preflight_ok.headers.get("access-control-allow-credentials") == "false"

    preflight_denied = client.options(
        "/api/v1/accounts/vault/instagram/import-from-extension",
        headers={
            "Origin": "chrome-extension://evilunknownextensionid0000000000",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight_denied.status_code == 403
    assert "access-control-allow-origin" not in preflight_denied.headers


def test_extension_manifest_and_migration_0014_hygiene():
    manifest = json.loads(Path("extension/manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert set(manifest["permissions"]) == {"cookies", "storage", "tabs"}
    joined_hosts = " ".join(manifest["host_permissions"])
    for domain in ("instagram.com", "facebook.com", "x.com", "twitter.com", "reddit.com"):
        assert domain in joined_hosts
    assert "http://localhost:8000/*" in manifest["host_permissions"]

    popup_js = Path("extension/popup.js").read_text(encoding="utf-8")
    assert 'credentials: "omit"' in popup_js
    assert "google-analytics" not in popup_js.lower()
    assert "chrome.cookies.getAll" in popup_js

    readme = Path("extension/README.md").read_text(encoding="utf-8").lower()
    assert "no analytics" in readme
    assert "no third-party" in readme
    assert "no remote code" in readme

    sql = Path("supabase/migrations/0014_extension_connect_codes.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.extension_connect_codes" in sql
    assert "consume_extension_connect_code" in sql


def test_storage_state_import_without_page_factory_refuses_to_store_unverified_session(
    tmp_path: Path,
):
    secret = "test-jwt-secret-no-probe-32-bytes!"
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=fernet_key,
    )
    repo = InMemoryRepository()
    enc = TokenEncryptor(fernet_key)
    # No page_factory -> health probe cannot run!
    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=None)
    registry = SocialConnectorRegistry()

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_token_encryptor] = lambda: enc
    app.dependency_overrides[get_session_manager] = lambda: mgr
    app.dependency_overrides[get_connector_registry] = lambda: registry
    client = TestClient(app)

    user_id = uuid4()
    token = jwt.encode(
        {
            "sub": str(user_id),
            "email": "noprobe@example.com",
            "aud": "authenticated",
            "exp": int(time.time()) + 3600,
        },
        secret,
        algorithm="HS256",
    )
    resp = client.post(
        "/api/v1/accounts/vault/instagram/import-session",
        headers={"Authorization": f"Bearer {token}"},
        json={"storage_state": _valid_ig_state(), "vault_consent_accepted": True},
    )
    assert resp.status_code == 422
    assert "probe" in resp.json()["detail"].lower()
    assert repo.get_vault_status(user_id, PlatformSlug.INSTAGRAM) is None

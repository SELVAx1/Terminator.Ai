"""Unit tests for FastAPI endpoints, tenant isolation, and AgentRunnerFactory."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.main import create_app
from backend.schemas.domain import AgentFramework
from backend.services.agent_runner_factory import get_agent_runner


def _make_auth_header(user_id, secret: str) -> dict[str, str]:
    token = jwt.encode(
        {
            "sub": str(user_id),
            "email": "tester@example.com",
            "role": "authenticated",
            "aud": "authenticated",
            "exp": datetime.now(UTC) + timedelta(minutes=15),
        },
        secret,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def test_agent_runner_factory_switches_frameworks():
    adk = get_agent_runner(Settings(agent_framework="google_adk"))
    foundry = get_agent_runner(Settings(agent_framework="azure_foundry"))
    assert adk.framework == AgentFramework.GOOGLE_ADK
    assert foundry.framework == AgentFramework.AZURE_FOUNDRY


def test_platforms_priority_and_tenant_isolation(monkeypatch):
    secret = "test-jwt-secret-at-least-32-bytes-long"
    monkeypatch.setenv("SUPABASE_JWT_SECRET", secret)
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode("utf-8"))
    monkeypatch.setenv("APP_ENV", "test")

    from backend.config import get_settings

    get_settings.cache_clear()
    app = create_app()
    client = TestClient(app)

    # 1. Health check
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    # 2. Platforms strictly ordered: twitter -> instagram -> facebook -> reddit
    platforms_resp = client.get("/api/v1/platforms")
    assert platforms_resp.status_code == 200
    slugs = [p["slug"] for p in platforms_resp.json()]
    assert slugs == ["twitter", "instagram", "facebook", "reddit"]

    # 3. Tenant isolation on identity profiles and campaigns
    user_a = uuid4()
    user_b = uuid4()
    headers_a = _make_auth_header(user_a, secret)
    headers_b = _make_auth_header(user_b, secret)

    create_prof = client.post(
        "/api/v1/profiles",
        headers=headers_a,
        json={
            "profile_label": "Primary",
            "full_name": "Alex Rivera",
            "known_usernames": ["alexr"],
            "emails": ["alex@example.com"],
        },
    )
    assert create_prof.status_code == 201
    profile_id = create_prof.json()["id"]
    assert len(create_prof.json()["email_hashes"]) == 1

    # User B cannot see or delete User A's profile
    assert client.get("/api/v1/profiles", headers=headers_b).json() == []
    assert client.delete(f"/api/v1/profiles/{profile_id}", headers=headers_b).status_code == 404

    # User A creates campaign and triggers runner
    camp_resp = client.post(
        "/api/v1/campaigns",
        headers=headers_a,
        json={"title": "Twitter Discovery", "target_platforms": ["twitter"]},
    )
    assert camp_resp.status_code == 201
    campaign_id = camp_resp.json()["id"]

    # User B cannot view User A's campaign
    assert client.get(f"/api/v1/campaigns/{campaign_id}", headers=headers_b).status_code == 404

    run_resp = client.post(f"/api/v1/campaigns/{campaign_id}/run", headers=headers_a)
    assert run_resp.status_code == 200
    assert run_resp.json()["framework"] == "google_adk"

    # 4. Legacy password endpoint is gone; Session Import requires consent, validates cookies, never echoes secrets, and deletes cleanly
    legacy_pw = client.post(
        "/api/v1/accounts/vault/twitter",
        headers=headers_a,
        json={"username": "alex_x", "password": "MySecretPassword", "vault_consent_accepted": True},
    )
    assert legacy_pw.status_code in (404, 405)

    valid_storage = {
        "cookies": [
            {"name": "auth_token", "value": "tok_secret_value_1", "domain": ".x.com", "path": "/"},
            {"name": "ct0", "value": "csrf_secret_value_1", "domain": ".x.com", "path": "/"},
            {"name": "twid", "value": "u=1001", "domain": ".x.com", "path": "/"},
        ],
        "origins": [],
    }
    no_consent = client.post(
        "/api/v1/accounts/vault/twitter/import-session",
        headers=headers_a,
        json={"storage_state": valid_storage, "vault_consent_accepted": False},
    )
    assert no_consent.status_code == 400

    from backend.api.deps import _get_in_memory_repo, get_session_manager
    from backend.integrations.social_media.browser.selectors import TWITTER_SELECTORS
    from backend.integrations.social_media.browser.session_manager import SessionManager

    class _HealthProbeFakePage:
        url = TWITTER_SELECTORS.home_url

        async def hydrate_session(self, _cookies, _origins) -> None:
            return None

        async def goto(self, url: str) -> None:
            self.url = url

        async def has_selector(self, selector: str) -> bool:
            return selector == TWITTER_SELECTORS.authenticated_indicator

        async def close(self) -> None:
            return None

    probe_mgr = SessionManager(
        repo=_get_in_memory_repo(),
        page_factory=lambda _d: _HealthProbeFakePage(),
    )
    app.dependency_overrides[get_session_manager] = lambda: probe_mgr

    add_vault = client.post(
        "/api/v1/accounts/vault/twitter/import-session",
        headers=headers_a,
        json={"storage_state": valid_storage, "vault_consent_accepted": True},
    )
    assert add_vault.status_code == 201
    assert "tok_secret_value_1" not in add_vault.text
    assert "csrf_secret_value_1" not in add_vault.text

    # User B cannot see or delete User A's imported session
    assert client.get("/api/v1/accounts/vault", headers=headers_b).json() == []
    assert client.delete("/api/v1/accounts/vault/twitter", headers=headers_b).status_code == 404

    del_vault = client.delete("/api/v1/accounts/vault/twitter", headers=headers_a)
    assert del_vault.status_code == 200
    assert del_vault.json()["profile_destroyed"] is True

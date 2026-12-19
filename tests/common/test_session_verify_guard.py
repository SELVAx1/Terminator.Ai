"""Tests for Item 21: only a BrowserSessionConnector may return LOGGED_IN on session challenge resolve."""

import time
from uuid import uuid4

import jwt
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
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.main import create_app
from backend.schemas.domain import PlatformSlug


class _NoopPage:
    async def fill_input(self, _sel: str, _val: str) -> None:
        return None

    async def click(self, _sel: str) -> None:
        return None


def test_simulated_connector_cannot_report_logged_in_session(tmp_path):
    secret = "test-jwt-secret-item21-minimum-32-bytes"
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=Fernet.generate_key().decode("utf-8"),
    )
    repo = InMemoryRepository()
    mgr = SessionManager(repo=repo, profile_root=tmp_path)
    registry = SocialConnectorRegistry()
    registry.register(SimulatedSocialConnector(PlatformSlug.TWITTER, 1, simulated_items=[]))

    user_id = uuid4()
    mgr.mark_needs_user(user_id, PlatformSlug.TWITTER, reason="otp", url="https://x.com/challenge")
    mgr._live_pages[(user_id, PlatformSlug.TWITTER)] = _NoopPage()

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_session_manager] = lambda: mgr
    app.dependency_overrides[get_connector_registry] = lambda: registry
    client = TestClient(app)

    token = jwt.encode(
        {
            "sub": str(user_id),
            "email": "user@example.com",
            "aud": "authenticated",
            "exp": int(time.time()) + 3600,
        },
        secret,
        algorithm="HS256",
    )
    resp = client.post(
        "/api/v1/sessions/twitter/challenge",
        headers={"Authorization": f"Bearer {token}"},
        json={"code": "123456", "challenge_completed": True},
    )
    assert resp.status_code == 200
    assert resp.json()["outcome"] == "UNVERIFIABLE"
    sess = repo.get_browser_session(user_id, PlatformSlug.TWITTER)
    assert sess is not None
    assert sess.session_status != "active"

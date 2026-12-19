"""Tests for Item 22: SSE events endpoint rejects query-string JWTs (Authorization header only)."""

import time
from uuid import uuid4

import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api.deps import get_repository, get_settings
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.main import create_app
from backend.schemas.domain import AgentFramework, CampaignCreate, PlatformSlug


def test_events_endpoint_rejects_query_string_access_token():
    secret = "test-jwt-secret-item22-minimum-32-bytes"
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=Fernet.generate_key().decode("utf-8"),
    )
    repo = InMemoryRepository()
    user_id = uuid4()
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="SSE Auth Test", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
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

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    client = TestClient(app)

    with client.stream("GET", f"/api/v1/campaigns/{campaign.id}/events?access_token={token}") as resp:
        assert resp.status_code == 401

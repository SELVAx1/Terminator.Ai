"""Tests for Item 19: account_deletion affordance is rejected (501) and unused tool removed."""

import time
from uuid import uuid4

import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api.deps import get_repository, get_settings
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.main import create_app
from backend.tools.gateway import ToolGateway


def test_post_consents_account_deletion_is_rejected_not_implemented():
    secret = "test-jwt-secret-item19-minimum-32-bytes"
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=Fernet.generate_key().decode("utf-8"),
    )
    repo = InMemoryRepository()
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    client = TestClient(app)

    user_id = uuid4()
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
        "/api/v1/consents",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "action_type": "account_deletion",
            "vault_id": str(uuid4()),
            "confirmation_phrase": "DELETE TWITTER owner",
        },
    )
    assert resp.status_code == 501
    assert "not enabled" in resp.text.lower() or "disabled" in resp.text.lower()


def test_tool_gateway_has_no_unused_account_deletion_guard():
    assert not hasattr(ToolGateway, "validate_account_deletion_guard")

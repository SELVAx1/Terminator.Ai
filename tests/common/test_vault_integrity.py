"""Tests for Item 20: vault connected requires decryptable secret; corrupt ciphertext is distinct."""

import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api.deps import get_repository, get_settings, get_token_encryptor
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.main import create_app
from backend.schemas.domain import PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import (
    VaultConnectionState,
    get_vault_connection_state,
    is_platform_connected,
)


def test_profile_path_without_secret_is_not_connected():
    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    user_id = uuid4()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state="",
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path="/profiles/u1/instagram",
    )
    assert (
        get_vault_connection_state(repo, user_id, PlatformSlug.INSTAGRAM, encryptor=enc)
        == VaultConnectionState.NOT_CONNECTED
    )
    assert is_platform_connected(repo, user_id, PlatformSlug.INSTAGRAM, encryptor=enc) is False


def test_corrupt_ciphertext_reports_distinct_state_in_vault_and_api():
    secret = "test-jwt-secret-item20-minimum-32-bytes"
    fernet_key = Fernet.generate_key().decode("utf-8")
    enc = TokenEncryptor(fernet_key)
    repo = InMemoryRepository()
    user_id = uuid4()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state="not-a-valid-fernet-token",
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path="/profiles/u1/twitter",
    )

    state = get_vault_connection_state(repo, user_id, PlatformSlug.TWITTER, encryptor=enc)
    assert state == VaultConnectionState.CORRUPT_CIPHERTEXT
    assert state != VaultConnectionState.NOT_CONNECTED
    assert is_platform_connected(repo, user_id, PlatformSlug.TWITTER, encryptor=enc) is False

    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=fernet_key,
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_token_encryptor] = lambda: enc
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
    resp = client.get("/api/v1/accounts/vault", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["connection_state"] == "corrupt_ciphertext"
    assert rows[0]["error_code"] == "vault_corrupt_ciphertext"


def test_persistent_profile_with_missing_directory_is_not_connected(tmp_path):
    from backend.security.vault import encode_persistent_profile_state

    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    user_id = uuid4()
    missing_dir = tmp_path / "does_not_exist"
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state(str(missing_dir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(missing_dir),
    )
    state = get_vault_connection_state(repo, user_id, PlatformSlug.INSTAGRAM, encryptor=enc)
    assert state == VaultConnectionState.PROFILE_MISSING
    assert is_platform_connected(repo, user_id, PlatformSlug.INSTAGRAM, encryptor=enc) is False


def test_missing_encryptor_fails_closed_instead_of_reporting_connected(tmp_path):
    from backend.security.vault import encode_persistent_profile_state

    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    user_id = uuid4()
    profile_dir = tmp_path / "ig_profile"
    profile_dir.mkdir()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state(str(profile_dir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(profile_dir),
    )
    state = get_vault_connection_state(repo, user_id, PlatformSlug.INSTAGRAM, encryptor=None)
    assert state == VaultConnectionState.ENCRYPTION_KEY_MISSING
    assert is_platform_connected(repo, user_id, PlatformSlug.INSTAGRAM, encryptor=None) is False

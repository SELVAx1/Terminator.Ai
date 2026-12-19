"""Tests for Item 2: DB-backed approval_card_id binding, atomic consumption, and action binding."""

import concurrent.futures
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api import deps
from backend.api.deps import (
    get_connector_registry,
    get_repository,
    get_session_manager,
    get_settings,
)
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.main import create_app
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ConsentGrantRequest,
    ContentType,
    LifecycleStatus,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import encode_persistent_profile_state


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


def _setup_app(monkeypatch):
    secret = "test-jwt-secret-item2-minimum-32-bytes"
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=fernet_key,
        agent_framework="google_adk",
    )
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", fernet_key)
    repo = InMemoryRepository()
    registry = SocialConnectorRegistry()
    _ = deps

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_connector_registry] = lambda: registry
    # Keep default session manager lazy/unused unless needed
    _ = get_session_manager
    return app, repo, secret, fernet_key


def _seed_campaign_with_confirmed_footprints(repo: InMemoryRepository, user_id, fernet_key: str, count: int = 2):
    platform = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert platform is not None
    enc = TokenEncryptor(fernet_key)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state("sim://twitter")),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path="sim://twitter",
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="Item 2 Consent Binding",
            target_platforms=[PlatformSlug.TWITTER],
            is_simulation=True,
        ),
        AgentFramework.GOOGLE_ADK,
    )
    fps = []
    for i in range(count):
        fp = repo.create_or_update_footprint(
            user_id=user_id,
            campaign_id=campaign.id,
            platform_id=platform.id,
            vault_id=None,
            external_item_id=f"item2-tw-{i}",
            content_type=ContentType.POST,
            source_url=f"https://x.com/owner/status/200{i}",
            content_hash=f"hash-{i}",
            redacted_preview=f"Own post {i}",
            pii_categories=["public_content"],
            match_classification=MatchClassification.CONFIRMED_MATCH,
            confidence_score=0.98,
            removal_strategy=RemovalStrategy.SIMULATED,
            status=LifecycleStatus.PLANNED,
        )
        repo.add_footprint_evidence(
            user_id=user_id,
            footprint_id=fp.id,
            evidence_type="identity_signal",
            evidence_payload={"signals": ["authenticated_handle_match"], "confidence_score": 0.98},
            sha256_digest=f"sig-{i}",
        )
        fps.append(fp)
    return campaign, fps


def test_post_consents_arbitrary_ids_without_approval_card_returns_403(monkeypatch):
    app, repo, secret, fernet_key = _setup_app(monkeypatch)
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)
    campaign, fps = _seed_campaign_with_confirmed_footprints(repo, user_id, fernet_key, count=1)

    resp = client.post(
        "/api/v1/consents",
        headers=headers,
        json={
            "campaign_id": str(campaign.id),
            "action_type": "content_removal",
            "footprint_ids": [str(fps[0].id)],
        },
    )
    assert resp.status_code == 403
    assert repo.list_consents(user_id, campaign.id) == []


def test_subset_ids_rejected_and_exact_reordered_set_accepted(monkeypatch):
    app, repo, secret, fernet_key = _setup_app(monkeypatch)
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)
    campaign, fps = _seed_campaign_with_confirmed_footprints(repo, user_id, fernet_key, count=2)

    card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=secrets.token_urlsafe(32),
        footprint_ids=[fps[0].id, fps[1].id],
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="content_removal",
    )
    assert card_id is not None

    # Subset must be rejected (requires exact set equality)
    subset_resp = client.post(
        "/api/v1/consents",
        headers=headers,
        json={
            "campaign_id": str(campaign.id),
            "action_type": "content_removal",
            "footprint_ids": [str(fps[0].id)],
            "approval_card_id": str(card_id),
        },
    )
    assert subset_resp.status_code == 403

    # Exact same set in reversed order must succeed and remain unconsumed until now
    ok_resp = client.post(
        "/api/v1/consents",
        headers=headers,
        json={
            "campaign_id": str(campaign.id),
            "action_type": "content_removal",
            "footprint_ids": [str(fps[1].id), str(fps[0].id)],
            "approval_card_id": str(card_id),
        },
    )
    assert ok_resp.status_code == 201
    assert ok_resp.json()["approval_card_id"] == str(card_id)


def test_concurrent_requests_same_approval_card_yield_one_201_one_403(monkeypatch):
    app, repo, secret, fernet_key = _setup_app(monkeypatch)
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)
    campaign, fps = _seed_campaign_with_confirmed_footprints(repo, user_id, fernet_key, count=1)

    card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=secrets.token_urlsafe(32),
        footprint_ids=[fps[0].id],
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="content_removal",
    )
    body = {
        "campaign_id": str(campaign.id),
        "action_type": "content_removal",
        "footprint_ids": [str(fps[0].id)],
        "approval_card_id": str(card_id),
    }

    def _call():
        return client.post("/api/v1/consents", headers=headers, json=body).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted([pool.submit(_call).result(), pool.submit(_call).result()])

    assert statuses == [201, 403]


def test_hide_card_replayed_for_delete_and_cross_campaign_and_expired_return_403(monkeypatch):
    app, repo, secret, fernet_key = _setup_app(monkeypatch)
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)
    camp_a, fps_a = _seed_campaign_with_confirmed_footprints(repo, user_id, fernet_key, count=1)
    camp_b, _ = _seed_campaign_with_confirmed_footprints(repo, user_id, fernet_key, count=1)

    hide_card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=camp_a.id,
        raw_token=secrets.token_urlsafe(32),
        footprint_ids=[fps_a[0].id],
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="hide",
    )
    assert (
        client.post(
            "/api/v1/consents",
            headers=headers,
            json={
                "campaign_id": str(camp_a.id),
                "action_type": "content_removal",
                "footprint_ids": [str(fps_a[0].id)],
                "approval_card_id": str(hide_card_id),
            },
        ).status_code
        == 403
    )

    camp_a_card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=camp_a.id,
        raw_token=secrets.token_urlsafe(32),
        footprint_ids=[fps_a[0].id],
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="content_removal",
    )
    assert (
        client.post(
            "/api/v1/consents",
            headers=headers,
            json={
                "campaign_id": str(camp_b.id),
                "action_type": "content_removal",
                "footprint_ids": [str(fps_a[0].id)],
                "approval_card_id": str(camp_a_card_id),
            },
        ).status_code
        == 403
    )

    expired_card_id = repo.create_approval_token(
        user_id=user_id,
        campaign_id=camp_a.id,
        raw_token=secrets.token_urlsafe(32),
        footprint_ids=[fps_a[0].id],
        expires_at=datetime.now(UTC) - timedelta(seconds=10),
        action_type="content_removal",
    )
    assert (
        client.post(
            "/api/v1/consents",
            headers=headers,
            json={
                "campaign_id": str(camp_a.id),
                "action_type": "content_removal",
                "footprint_ids": [str(fps_a[0].id)],
                "approval_card_id": str(expired_card_id),
            },
        ).status_code
        == 403
    )


def test_direct_db_consent_with_fabricated_or_missing_approval_card_id_blocked_on_execute(monkeypatch):
    app, repo, secret, fernet_key = _setup_app(monkeypatch)
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)
    campaign, fps = _seed_campaign_with_confirmed_footprints(repo, user_id, fernet_key, count=1)

    fabricated_consent = repo.grant_consent(
        user_id,
        ConsentGrantRequest(
            campaign_id=campaign.id,
            action_type=ConsentActionType.CONTENT_REMOVAL,
            footprint_ids=[fps[0].id],
            approval_card_id=uuid4(),
        ),
    )
    exec_fab = client.post(
        f"/api/v1/campaigns/{campaign.id}/execute",
        headers=headers,
        json={
            "footprint_id": str(fps[0].id),
            "consent_id": str(fabricated_consent.id),
            "platform": "twitter",
        },
    )
    assert exec_fab.status_code == 403
    assert repo.list_deletion_requests(user_id, campaign.id) == []

    missing_consent = repo.grant_consent(
        user_id,
        ConsentGrantRequest(
            campaign_id=campaign.id,
            action_type=ConsentActionType.CONTENT_REMOVAL,
            footprint_ids=[fps[0].id],
        ),
    )
    exec_missing = client.post(
        f"/api/v1/campaigns/{campaign.id}/execute",
        headers=headers,
        json={
            "footprint_id": str(fps[0].id),
            "consent_id": str(missing_consent.id),
            "platform": "twitter",
        },
    )
    assert exec_missing.status_code == 403
    assert repo.list_deletion_requests(user_id, campaign.id) == []


def test_migration_0007_enforces_fk_unique_index_and_atomic_consume():
    sql = Path("supabase/migrations/0007_consent_approval_card_binding.sql").read_text(
        encoding="utf-8"
    )
    assert "REFERENCES public.approval_tokens(id)" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_consents_approval_card_id" in sql
    assert "action_type" in sql
    assert "consumed_at" in sql
    assert "UPDATE public.approval_tokens" in sql
    assert "RETURNING id" in sql
    _ = json

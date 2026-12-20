"""Tests for Item 12: durable execution_jobs table + non-blocking background approval execution."""

import asyncio
import secrets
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
)
from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.main import create_app
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ContentType,
    LifecycleStatus,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import encode_persistent_profile_state


def _make_auth_header(user_id, secret: str) -> dict[str, str]:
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
    return {"Authorization": f"Bearer {token}"}


def test_approve_ten_items_returns_in_under_one_second_with_job_id(tmp_path: Path):
    secret = "test-jwt-secret-item12-minimum-32-bytes"
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        supabase_jwt_secret=secret,
        token_encryption_key=fernet_key,
        agent_framework="google_adk",
    )
    repo = InMemoryRepository()
    enc = TokenEncryptor(fernet_key)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    from backend.integrations.social_media.browser.session_manager import SessionManager

    mgr = SessionManager(repo=repo, profile_root=tmp_path)
    registry = SocialConnectorRegistry()

    from backend.integrations.social_media.simulator import SimulatedSocialConnector

    registry.register(
        SimulatedSocialConnector(PlatformSlug.TWITTER, 1, simulated_items=[], authenticated_handle="owner")
    )

    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state("sim://twitter")),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path="sim://twitter",
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="10 Item Job Test", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
    plat = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert plat is not None
    fp_ids = []
    for i in range(10):
        fp = repo.create_or_update_footprint(
            user_id=user_id,
            campaign_id=campaign.id,
            platform_id=plat.id,
            vault_id=None,
            external_item_id=f"job-tw-{i}",
            content_type=ContentType.POST,
            source_url=f"https://x.com/owner/status/900{i}",
            content_hash=f"h-{i}",
            redacted_preview=f"Post {i}",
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
        fp_ids.append(fp.id)

    raw_token = secrets.token_urlsafe(32)
    repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=raw_token,
        footprint_ids=fp_ids,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="content_removal",
    )

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_session_manager] = lambda: mgr
    app.dependency_overrides[get_connector_registry] = lambda: registry

    # Monkeypatch slow deletion to prove HTTP endpoint does NOT block waiting for pauses
    from backend.tools.gateway import ToolGateway

    orig_exec = ToolGateway.execute_supported_content_removal

    async def _slow_exec(self, **kwargs):
        await asyncio.sleep(0.25)
        return await orig_exec(self, **kwargs)

    ToolGateway.execute_supported_content_removal = _slow_exec  # type: ignore[method-assign]
    try:
        client = TestClient(app)
        t0 = time.perf_counter()
        resp = client.post(
            "/api/v1/consents/approve-card",
            headers=headers,
            json={
                "campaign_id": str(campaign.id),
                "confirm_token": raw_token,
                "footprint_ids": [str(f) for f in fp_ids],
            },
        )
        elapsed = time.perf_counter() - t0
    finally:
        ToolGateway.execute_supported_content_removal = orig_exec  # type: ignore[method-assign]

    assert resp.status_code in (200, 202)
    assert elapsed < 1.0, f"approve-card blocked for {elapsed:.2f}s (expected < 1.0s)"
    body = resp.json()
    assert "job_id" in body
    job_id = body["job_id"]

    job_resp = client.get(f"/api/v1/consents/jobs/{job_id}", headers=headers)
    assert job_resp.status_code == 200
    assert job_resp.json()["id"] == job_id
    assert job_resp.json()["total_items"] == 10


def test_migration_0010_defines_execution_jobs_table():
    sql = Path("supabase/migrations/0010_execution_jobs.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.execution_jobs" in sql
    assert "attempt_count" in sql
    assert "last_error" in sql
    assert "pause_reason" in sql


def test_reconcile_orphaned_execution_jobs_marks_stale_failed_and_preserves_terminal():
    repo = InMemoryRepository()
    user_id = uuid4()
    campaign_id = uuid4()
    consent_id = uuid4()
    j_queued = repo.create_execution_job(
        user_id=user_id, campaign_id=campaign_id, consent_id=consent_id, footprint_ids=[uuid4()]
    )
    j_running = repo.create_execution_job(
        user_id=user_id, campaign_id=campaign_id, consent_id=consent_id, footprint_ids=[uuid4()]
    )
    j_done = repo.create_execution_job(
        user_id=user_id, campaign_id=campaign_id, consent_id=consent_id, footprint_ids=[uuid4()]
    )
    repo.update_execution_job(user_id, j_running["id"], {"status": "running"})
    repo.update_execution_job(user_id, j_done["id"], {"status": "completed"})

    reclaimed = repo.reconcile_orphaned_execution_jobs()
    assert reclaimed == 2
    assert repo.get_execution_job(user_id, j_queued["id"])["status"] == "failed"
    assert repo.get_execution_job(user_id, j_running["id"])["status"] == "failed"
    assert "restarted" in (repo.get_execution_job(user_id, j_running["id"])["last_error"] or "").lower()
    assert repo.get_execution_job(user_id, j_done["id"])["status"] == "completed"

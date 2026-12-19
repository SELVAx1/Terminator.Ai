"""Tests for Item 15: duplicate footprints (duplicate_of_id set) are skipped in both execution loops."""

import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from agents.shared.orchestration.pipeline import SharedAgentToolSet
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
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ContentType,
    LifecycleStatus,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import encode_persistent_profile_state
from backend.tools.gateway import ToolGateway


def _seed_primary_and_duplicate(repo: InMemoryRepository, user_id, campaign_id, plat_id):
    primary = repo.create_or_update_footprint(
        user_id=user_id,
        campaign_id=campaign_id,
        platform_id=plat_id,
        vault_id=None,
        external_item_id="dup-primary-1",
        content_type=ContentType.POST,
        source_url="https://x.com/owner/status/101",
        content_hash="same-hash",
        redacted_preview="Hello world",
        pii_categories=["public_content"],
        match_classification=MatchClassification.CONFIRMED_MATCH,
        confidence_score=0.98,
        removal_strategy=RemovalStrategy.SIMULATED,
        status=LifecycleStatus.PLANNED,
    )
    dup = repo.create_or_update_footprint(
        user_id=user_id,
        campaign_id=campaign_id,
        platform_id=plat_id,
        vault_id=None,
        external_item_id="dup-copy-2",
        content_type=ContentType.POST,
        source_url="https://x.com/owner/status/102",
        content_hash="same-hash",
        redacted_preview="Hello world",
        pii_categories=["public_content"],
        match_classification=MatchClassification.CONFIRMED_MATCH,
        confidence_score=0.98,
        removal_strategy=RemovalStrategy.SIMULATED,
        status=LifecycleStatus.PLANNED,
        duplicate_of_id=primary.id,
    )
    for fp in (primary, dup):
        repo.add_footprint_evidence(
            user_id=user_id,
            footprint_id=fp.id,
            evidence_type="identity_signal",
            evidence_payload={"signals": ["authenticated_handle_match"], "confidence_score": 0.98},
            sha256_digest=f"sig-{fp.id}",
        )
    return primary, dup


@pytest.mark.asyncio
async def test_pipeline_execution_skips_duplicate_footprint():
    repo = InMemoryRepository()
    user_id = uuid4()
    registry = SocialConnectorRegistry()
    registry.register(
        SimulatedSocialConnector(PlatformSlug.TWITTER, 1, simulated_items=[], authenticated_handle="owner")
    )
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Dup Pipeline", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
    plat = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert plat is not None
    primary, dup = _seed_primary_and_duplicate(repo, user_id, campaign.id, plat.id)

    tok = repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token="dup-tok",
        footprint_ids=[primary.id, dup.id],
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="content_removal",
    )
    assert (
        repo.consume_approval_and_grant_consent(
            user_id=user_id,
            campaign_id=campaign.id,
            action_type=ConsentActionType.CONTENT_REMOVAL,
            requested_footprint_ids=[primary.id, dup.id],
            approval_card_id=tok,
        )
        is not None
    )

    gateway = ToolGateway(repo=repo, connectors=registry)
    toolset = SharedAgentToolSet(repo=repo, gateway=gateway)

    executed, stage = await toolset.run_execution_stage(
        user_id=user_id,
        campaign_id=campaign.id,
        planned=[(primary, PlatformSlug.TWITTER), (dup, PlatformSlug.TWITTER)],
    )
    executed_ids = [fp.id for fp, _slug, _req_id in executed]
    assert executed_ids == [primary.id]
    assert dup.id not in executed_ids
    assert any(
        tc.get("footprint_id") == str(dup.id) and tc.get("skipped") == "duplicate"
        for tc in stage.tool_calls
    )


def test_approve_card_job_skips_duplicate_footprint(tmp_path: Path):
    secret = "test-jwt-secret-item15-minimum-32-bytes"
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
    headers = {"Authorization": f"Bearer {token}"}

    mgr = SessionManager(repo=repo, profile_root=tmp_path)
    registry = SocialConnectorRegistry()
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
        CampaignCreate(title="Dup Job", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
    plat = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert plat is not None
    primary, dup = _seed_primary_and_duplicate(repo, user_id, campaign.id, plat.id)

    raw_token = secrets.token_urlsafe(32)
    repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign.id,
        raw_token=raw_token,
        footprint_ids=[primary.id, dup.id],
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        action_type="content_removal",
    )

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_session_manager] = lambda: mgr
    app.dependency_overrides[get_connector_registry] = lambda: registry

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/consents/approve-card",
            headers=headers,
            json={
                "campaign_id": str(campaign.id),
                "confirm_token": raw_token,
                "footprint_ids": [str(primary.id), str(dup.id)],
            },
        )
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]
        deadline = time.monotonic() + 5.0
        job_data = None
        while time.monotonic() < deadline:
            jr = client.get(f"/api/v1/consents/jobs/{job_id}", headers=headers)
            assert jr.status_code == 200
            if jr.json()["status"] in ("completed", "paused", "failed"):
                job_data = jr.json()
                break
            time.sleep(0.05)

    assert job_data is not None
    assert job_data["status"] == "completed"
    assert job_data["result_summary"]["executed_count"] == 1

"""Regression tests enforcing single-resolution stored run mode across all five pipeline stages."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem, VerificationProbeResult
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ConsentGrantRequest,
    ContentType,
    ExecutionMode,
    LifecycleStatus,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
    VerificationOutcome,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider, RunModeDecision, resolve_run_mode
from backend.services.report_service import build_campaign_report
from backend.tools.gateway import RunModeMismatchError, ToolGateway


class _LiveIGFakePage:
    def __init__(self, handle: str = "handle_a") -> None:
        self.url = "about:blank"
        self._handle = handle
        self.deleted_urls: set[str] = set()
        self.selectors: set[str] = {INSTAGRAM_SELECTORS.authenticated_indicator}
        self._cookies = [
            {
                "name": "sessionid",
                "value": "ig_live_sess_val",
                "domain": ".instagram.com",
                "path": "/",
                "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
            }
        ]

    async def refresh_url(self) -> str:
        return self.url

    async def goto(self, url: str) -> None:
        self.url = url
        self.selectors = {INSTAGRAM_SELECTORS.authenticated_indicator}
        if "/p/" in url:
            if url in self.deleted_urls:
                # Fresh navigation to a deleted post URL: platform shows tombstone.
                self.selectors.add(INSTAGRAM_SELECTORS.deletion_confirmed_indicator)
            else:
                self.selectors.add(INSTAGRAM_SELECTORS.menu_button)
                self.selectors.add(INSTAGRAM_SELECTORS.feed_item_selector)

    async def has_selector(self, sel: str) -> bool:
        return sel in self.selectors

    async def wait_for_selector(self, sel: str) -> bool:
        return sel in self.selectors

    async def observe_dom(self, **_kwargs) -> dict:
        if INSTAGRAM_SELECTORS.confirm_delete_button in self.selectors:
            return {
                "url": self.url,
                "title": "Confirm delete",
                "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
                "elements": [
                    {
                        "role": "button",
                        "name": "Delete",
                        "clickable": True,
                        "in_dialog": True,
                        "selector": INSTAGRAM_SELECTORS.confirm_delete_button,
                    }
                ],
            }
        return {
            "url": self.url,
            "title": "Post",
            "dialog": None,
            "elements": [
                {
                    "role": "button",
                    "name": "More options",
                    "clickable": True,
                    "selector": INSTAGRAM_SELECTORS.menu_button,
                }
            ],
        }

    async def click_observed(self, _index: int, element=None) -> None:
        if element is not None and element.selector:
            await self.click(element.selector)

    async def click(self, sel: str) -> None:
        if sel in (INSTAGRAM_SELECTORS.menu_button, INSTAGRAM_SELECTORS.delete_menu_item):
            self.selectors.add(INSTAGRAM_SELECTORS.confirm_delete_button)
        elif sel == INSTAGRAM_SELECTORS.confirm_delete_button:
            self.deleted_urls.add(self.url)
            self.selectors.discard(INSTAGRAM_SELECTORS.feed_item_selector)
            self.selectors.add(INSTAGRAM_SELECTORS.deletion_confirmed_indicator)

    async def get_context_cookies(self) -> list[dict]:
        return list(self._cookies)

    async def get_authenticated_handle(self, _sel: str = "") -> str | None:
        return f"https://www.instagram.com/{self._handle}/"

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        _ = max_items
        return [
            DiscoveredItem(
                external_item_id="LIVE1",
                content_type=ContentType.POST,
                source_url=f"https://www.instagram.com/{self._handle}/p/LIVE1/",
                text_content="Live post by handle_a",
                author_handle=self._handle,
            )
        ]

    async def close(self) -> None:
        return None


def _build_gateway(tmp_path: Path, *, connect_vault: bool):
    repo = InMemoryRepository()
    user_id = uuid4()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    page = _LiveIGFakePage()

    if connect_vault:
        state = json.dumps({"cookies": page._cookies, "origins": []})
        repo.upsert_session_vault(
            user_id=user_id,
            platform_slug=PlatformSlug.INSTAGRAM,
            encrypted_session_state=encryptor.encrypt(state),
            session_expires_at=datetime.now(UTC) + timedelta(days=30),
            last_verified_at=datetime.now(UTC),
            expiry_source="cookie",
        )

    async def _no_pause(_s: float) -> None:
        return None

    def _public_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) in page.deleted_urls:
            return httpx.Response(404, text="Post unavailable")
        return httpx.Response(200, text="Public post")

    sessions = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        page_factory=lambda _p: page,
    )
    async def _ig_nav_model(prompt: str) -> str:
        if "More options" in prompt:
            return json.dumps({"action": "click", "index": 1, "reason": "Open post menu"})
        if 'Dialog: "Delete post?"' in prompt:
            return json.dumps({"action": "request_commit", "index": 1, "reason": "Confirm delete"})
        return json.dumps({"action": "stop", "reason": "No delete button"})

    ig_conn = BrowserSessionConnector(
        selectors=INSTAGRAM_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=encryptor),
        session_manager=sessions,
        public_transport=httpx.MockTransport(_public_handler),
        pause_func=_no_pause,
        navigation_model_caller=_ig_nav_model,
    )
    registry = SocialConnectorRegistry()
    registry.register(ig_conn)
    gateway = ToolGateway(repo=repo, connectors=registry, encryptor=encryptor)
    return repo, user_id, gateway, ig_conn


def _issue_consent(repo: InMemoryRepository, user_id, campaign_id, fp_id):
    raw_tok = f"tok-{uuid4().hex}"
    repo.create_approval_token(
        user_id=user_id,
        campaign_id=campaign_id,
        raw_token=raw_tok,
        footprint_ids=[fp_id],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        action_type=ConsentActionType.CONTENT_REMOVAL.value,
    )
    tok_id = repo.consume_approval_token(
        user_id=user_id,
        campaign_id=campaign_id,
        raw_token=raw_tok,
        requested_footprint_ids=[fp_id],
        action_type=ConsentActionType.CONTENT_REMOVAL.value,
    )
    assert tok_id is not None
    return repo.grant_consent(
        user_id,
        ConsentGrantRequest(
            campaign_id=campaign_id,
            approval_card_id=tok_id,
            action_type=ConsentActionType.CONTENT_REMOVAL,
            footprint_ids=[fp_id],
        ),
        platform_slug=PlatformSlug.INSTAGRAM,
    )


@pytest.mark.asyncio
async def test_live_run_carries_live_mode_through_all_five_stages_and_never_uses_simulator(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    repo, user_id, gateway, _ig_conn = _build_gateway(tmp_path, connect_vault=True)
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="IG Live Session",
            target_platforms=[PlatformSlug.INSTAGRAM],
            is_simulation=False,
            live_platforms=[PlatformSlug.INSTAGRAM],
        ),
        AgentFramework.GOOGLE_ADK,
    )

    resolve_calls = 0
    real_resolve = resolve_run_mode

    def _counting_resolve(*args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return real_resolve(*args, **kwargs)

    with (
        patch("backend.tools.gateway.resolve_run_mode", side_effect=_counting_resolve),
        caplog.at_level(logging.INFO),
    ):
        # 1. Discovery
        discovered = await gateway.discover_platform_footprints(
            user_id=user_id,
            campaign_id=campaign.id,
            platform_slug=PlatformSlug.INSTAGRAM,
        )
        assert len(discovered) == 1
        fp_id = discovered[0]["footprint_id"]
        from uuid import UUID

        fp_uuid = UUID(fp_id)
        item = DiscoveredItem(
            external_item_id=discovered[0]["external_item_id"],
            content_type=ContentType.POST,
            source_url=discovered[0]["source_url"],
            text_content="Live post by handle_a",
            author_handle=discovered[0]["author_handle"],
            metadata=discovered[0]["metadata"],
        )

        # 2. Classification
        classified = gateway.classify_and_match_footprint(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            item=item,
        )
        assert classified.match_classification == MatchClassification.CONFIRMED_MATCH

        # 3. Planning
        planned = gateway.create_removal_plan_for_footprint(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            platform_slug=PlatformSlug.INSTAGRAM,
        )
        assert planned.removal_strategy == RemovalStrategy.BROWSER_SESSION

        # Regression check: transition_campaign_status must preserve live_platforms & stored run_mode
        gateway.transition_campaign_status(
            user_id=user_id,
            campaign_id=campaign.id,
            target_status=LifecycleStatus.CLASSIFIED,
        )
        gateway.transition_campaign_status(
            user_id=user_id,
            campaign_id=campaign.id,
            target_status=LifecycleStatus.PLANNED,
        )
        after_transition = repo.get_campaign(user_id, campaign.id)
        assert after_transition is not None
        assert after_transition.summary_stats.get("live_platforms") == ["instagram"]
        assert after_transition.summary_stats.get("run_mode") == "live"

        # 4. Execution
        consent = _issue_consent(repo, user_id, campaign.id, fp_uuid)
        req = await gateway.execute_supported_content_removal(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            consent_id=consent.id,
            platform_slug=PlatformSlug.INSTAGRAM,
        )
        assert req.execution_mode == ExecutionMode.BROWSER_SESSION
        assert req.status == LifecycleStatus.SUBMITTED

        # 5. Verification
        verif = await gateway.verify_footprint_removal(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            platform_slug=PlatformSlug.INSTAGRAM,
            deletion_request_id=req.id,
        )
        assert verif.outcome == VerificationOutcome.CONFIRMED_REMOVED
        assert "simulation sandbox dry-run" not in (verif.notes or "").lower()

    assert resolve_calls == 1
    assert gateway._sim_connectors == {}
    for stage in ("discovery", "classification", "planning", "execution", "verification"):
        assert f"run_mode stage={stage} campaign_id={campaign.id} platform=instagram stored_mode=live" in caplog.text

    report = build_campaign_report(repo=repo, user_id=user_id, campaign_id=campaign.id)
    assert report["execution_mode"] == "live"


@pytest.mark.asyncio
async def test_simulated_run_carries_simulated_mode_through_all_five_stages(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    repo, user_id, gateway, _ig_conn = _build_gateway(tmp_path, connect_vault=False)
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="IG Sandbox",
            target_platforms=[PlatformSlug.INSTAGRAM],
            is_simulation=True,
            live_platforms=[],
        ),
        AgentFramework.GOOGLE_ADK,
    )

    resolve_calls = 0
    real_resolve = resolve_run_mode

    def _counting_resolve(*args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return real_resolve(*args, **kwargs)

    with (
        patch("backend.tools.gateway.resolve_run_mode", side_effect=_counting_resolve),
        caplog.at_level(logging.INFO),
    ):
        discovered = await gateway.discover_platform_footprints(
            user_id=user_id,
            campaign_id=campaign.id,
            platform_slug=PlatformSlug.INSTAGRAM,
        )
        assert len(discovered) >= 1
        from uuid import UUID

        fp_uuid = UUID(discovered[0]["footprint_id"])
        item = DiscoveredItem(
            external_item_id=discovered[0]["external_item_id"],
            content_type=ContentType.POST,
            source_url=discovered[0]["source_url"],
            text_content="Simulated post",
            author_handle=discovered[0]["author_handle"],
            metadata=discovered[0]["metadata"],
        )
        gateway.classify_and_match_footprint(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            item=item,
        )
        repo.update_footprint_fields(
            user_id,
            fp_uuid,
            {"match_classification": MatchClassification.CONFIRMED_MATCH},
        )
        repo.add_footprint_evidence(
            user_id=user_id,
            footprint_id=fp_uuid,
            evidence_type="identity_signal",
            evidence_payload={
                "signals": ["authenticated_handle_match"],
                "confidence_score": 0.98,
                "risk_level": "medium",
            },
            sha256_digest="sim-auth-match",
        )
        planned = gateway.create_removal_plan_for_footprint(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            platform_slug=PlatformSlug.INSTAGRAM,
        )
        assert planned.removal_strategy == RemovalStrategy.SIMULATED
        gateway.transition_campaign_status(
            user_id=user_id,
            campaign_id=campaign.id,
            target_status=LifecycleStatus.CLASSIFIED,
        )
        gateway.transition_campaign_status(
            user_id=user_id,
            campaign_id=campaign.id,
            target_status=LifecycleStatus.PLANNED,
        )
        consent = _issue_consent(repo, user_id, campaign.id, fp_uuid)
        req = await gateway.execute_supported_content_removal(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            consent_id=consent.id,
            platform_slug=PlatformSlug.INSTAGRAM,
        )
        assert req.execution_mode == ExecutionMode.SIMULATED
        verif = await gateway.verify_footprint_removal(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            platform_slug=PlatformSlug.INSTAGRAM,
            deletion_request_id=req.id,
        )
        assert "simulation sandbox dry-run" in (verif.notes or "").lower()

    assert resolve_calls == 1
    for stage in ("discovery", "classification", "planning", "execution", "verification"):
        assert (
            f"run_mode stage={stage} campaign_id={campaign.id} platform=instagram stored_mode=simulated"
            in caplog.text
        )

    report = build_campaign_report(repo=repo, user_id=user_id, campaign_id=campaign.id)
    assert report["execution_mode"] == "simulated"


@pytest.mark.asyncio
async def test_stage_deviating_from_stored_mode_raises(tmp_path: Path):
    repo, user_id, gateway, ig_conn = _build_gateway(tmp_path, connect_vault=True)
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="IG Live Strict",
            target_platforms=[PlatformSlug.INSTAGRAM],
            is_simulation=False,
            live_platforms=[PlatformSlug.INSTAGRAM],
        ),
        AgentFramework.GOOGLE_ADK,
    )
    live_decision = gateway.resolve_and_store_run_mode(
        user_id=user_id,
        campaign=campaign,
        platform_slug=PlatformSlug.INSTAGRAM,
    )
    assert live_decision.is_live is True

    # Cannot overwrite stored live mode with simulated mid-run.
    sim_decision = RunModeDecision(
        mode="simulated",
        reason="tampered",
        global_simulation_off=False,
        platform_opted_in=False,
        vault_connected=False,
    )
    with pytest.raises(RunModeMismatchError):
        gateway.store_run_mode(
            user_id=user_id,
            campaign_id=campaign.id,
            platform_slug=PlatformSlug.INSTAGRAM,
            decision=sim_decision,
        )

    # Simulated connector, strategy, or execution mode inside a live run raises.
    sim_conn = SimulatedSocialConnector(platform_slug=PlatformSlug.INSTAGRAM, priority_order=2)
    with pytest.raises(RunModeMismatchError):
        gateway._assert_stage_matches_run_mode(
            campaign_id=campaign.id,
            platform_slug=PlatformSlug.INSTAGRAM,
            stage="execution",
            stored=live_decision,
            connector=sim_conn,
        )
    with pytest.raises(RunModeMismatchError):
        gateway._assert_stage_matches_run_mode(
            campaign_id=campaign.id,
            platform_slug=PlatformSlug.INSTAGRAM,
            stage="planning",
            stored=live_decision,
            strategy=RemovalStrategy.SIMULATED,
        )
    with pytest.raises(RunModeMismatchError):
        gateway._assert_stage_matches_run_mode(
            campaign_id=campaign.id,
            platform_slug=PlatformSlug.INSTAGRAM,
            stage="execution",
            stored=live_decision,
            exec_mode=ExecutionMode.SIMULATED,
        )

    # Real browser connector inside a simulated run raises.
    with pytest.raises(RunModeMismatchError):
        gateway._assert_stage_matches_run_mode(
            campaign_id=campaign.id,
            platform_slug=PlatformSlug.INSTAGRAM,
            stage="execution",
            stored=sim_decision,
            connector=ig_conn,
        )

    # Verification returning simulated dry-run notes inside a live run raises.
    discovered = await gateway.discover_platform_footprints(
        user_id=user_id,
        campaign_id=campaign.id,
        platform_slug=PlatformSlug.INSTAGRAM,
    )
    from uuid import UUID

    fp_uuid = UUID(discovered[0]["footprint_id"])

    async def _fake_sim_verify(**_kwargs):
        return VerificationProbeResult(
            outcome=VerificationOutcome.CONFIRMED_REMOVED,
            http_status=404,
            api_confirmed_absent=True,
            notes="Simulation sandbox dry-run: mock item marked absent in demo fixture.",
        )

    with (
        patch.object(ig_conn, "verify_item_removal", side_effect=_fake_sim_verify),
        pytest.raises(RunModeMismatchError),
    ):
        await gateway.verify_footprint_removal(
            user_id=user_id,
            campaign_id=campaign.id,
            footprint_id=fp_uuid,
            platform_slug=PlatformSlug.INSTAGRAM,
        )

    # Report refuses to silently emit simulated mode on a stored live campaign.
    plat = repo.get_platform_by_slug(PlatformSlug.INSTAGRAM)
    assert plat is not None
    consent = _issue_consent(repo, user_id, campaign.id, fp_uuid)
    repo.create_deletion_request(
        user_id=user_id,
        campaign_id=campaign.id,
        footprint_id=fp_uuid,
        consent_id=consent.id,
        vault_id=None,
        execution_mode=ExecutionMode.SIMULATED,
        operation_type="delete_post",  # type: ignore[arg-type]
        idempotency_key="mismatch-key",
        status=LifecycleStatus.SUBMITTED,
    )
    with pytest.raises(RuntimeError, match="Run mode mismatch"):
        build_campaign_report(repo=repo, user_id=user_id, campaign_id=campaign.id)

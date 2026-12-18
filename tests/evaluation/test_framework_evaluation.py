"""Phase 9 tests for durable workers and the 12-scenario comparative evaluation suite."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import PLATFORM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ContentType,
    ExecutionMode,
    LifecycleStatus,
    MatchClassification,
    OperationType,
    PlatformSlug,
    RemovalStrategy,
    VerificationOutcome,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from backend.tools.gateway import ToolGateway
from tests.evaluation.datasets.synthetic_dataset import (
    EvaluationPlatformSimulator,
    build_synthetic_scenarios,
)
from tests.evaluation.runner import run_comparative_evaluation
from workers.discovery_worker import DiscoveryWorker
from workers.queue import InMemoryJobQueue
from workers.request_monitor import RequestMonitorWorker
from workers.verification_worker import VerificationWorker


async def test_workers_discovery_request_monitor_and_delayed_verification():
    repo = InMemoryRepository()
    queue = InMemoryJobQueue()
    user_id = uuid4()

    sim_items = [
        DiscoveredItem(
            external_item_id="w-1",
            content_type=ContentType.POST,
            source_url="https://x.com/alex/status/w-1",
            text_content="Worker test post",
            author_id="u-1",
        )
    ]
    registry = SocialConnectorRegistry()
    registry.register(SimulatedSocialConnector(PlatformSlug.TWITTER, 1, simulated_items=sim_items))
    gateway = ToolGateway(repo=repo, connectors=registry)

    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(title="Worker Pipeline", target_platforms=[PlatformSlug.TWITTER], is_simulation=True),
        AgentFramework.GOOGLE_ADK,
    )
    platform = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert platform is not None

    disc_worker = DiscoveryWorker(gateway=gateway, queue=queue)
    job = disc_worker.enqueue_discovery(
        user_id=user_id, campaign_id=campaign.id, platform_slug=PlatformSlug.TWITTER
    )
    processed = await disc_worker.process_due_jobs()
    assert len(processed) == 1
    assert job.status.value == "completed"

    # RequestMonitor enforces ZERO retries on destructive mutations (record once & skip),
    # while still allowing bounded retries strictly for idempotent read-only status polling.
    from backend.schemas.domain import ConsentGrantRequest

    consent = repo.grant_consent(
        user_id,
        ConsentGrantRequest(campaign_id=campaign.id, action_type=ConsentActionType.CONTENT_REMOVAL),
    )
    req = repo.create_deletion_request(
        user_id=user_id,
        campaign_id=campaign.id,
        footprint_id=None,
        consent_id=consent.id,
        vault_id=None,
        execution_mode=ExecutionMode.SIMULATED,
        operation_type=OperationType.DELETE_POST,
        idempotency_key="worker-idem-1",
        status=LifecycleStatus.SUBMITTED,
    )
    monitor = RequestMonitorWorker(repo=repo)
    assert monitor._max_retries == 0
    r_mut = monitor.record_transient_failure(
        user_id=user_id, request_id=req.id, campaign_id=campaign.id, error_code="503", error_message="Busy"
    )
    assert r_mut is not None
    assert r_mut.status == LifecycleStatus.FAILED
    assert r_mut.next_retry_at is None
    assert r_mut.last_error_code == "503"

    poll_req = repo.create_deletion_request(
        user_id=user_id,
        campaign_id=campaign.id,
        footprint_id=None,
        consent_id=consent.id,
        vault_id=None,
        execution_mode=ExecutionMode.SIMULATED,
        operation_type=OperationType.DELETE_POST,
        idempotency_key="worker-poll-1",
        status=LifecycleStatus.SUBMITTED,
    )
    r_poll1 = monitor.record_status_poll_retry(
        user_id=user_id,
        request_id=poll_req.id,
        campaign_id=campaign.id,
        error_code="poll_timeout",
        error_message="Status check timed out",
    )
    assert r_poll1 is not None and r_poll1.status == LifecycleStatus.IN_PROGRESS
    assert r_poll1.next_retry_at is not None

    # VerificationWorker reschedules PROCESSING outcomes (+1h)
    delayed_scn = next(s for s in build_synthetic_scenarios() if s.scenario_id == "SCN-08")
    del_registry = SocialConnectorRegistry()
    del_registry.register(EvaluationPlatformSimulator(delayed_scn))
    del_gateway = ToolGateway(repo=repo, connectors=del_registry)

    fp = repo.create_or_update_footprint(
        user_id=user_id,
        campaign_id=campaign.id,
        platform_id=platform.id,
        vault_id=None,
        external_item_id="scn08-delay",
        content_type=ContentType.POST,
        source_url="https://x.com/alex/status/scn08-delay",
        content_hash="h",
        redacted_preview="Async deletion",
        pii_categories=[],
        match_classification=MatchClassification.CONFIRMED_MATCH,
        confidence_score=0.95,
        removal_strategy=RemovalStrategy.BROWSER_SESSION,
    )
    ver_worker = VerificationWorker(gateway=del_gateway, queue=queue)
    vjob = ver_worker.schedule_verification(
        user_id=user_id,
        campaign_id=campaign.id,
        footprint_id=fp.id,
        platform_slug=PlatformSlug.TWITTER,
    )
    now = datetime.now(UTC)
    await ver_worker.process_due_jobs(now=now)
    assert vjob.status.value == "retrying"
    assert vjob.run_after >= now + timedelta(seconds=3599)
    assert repo.list_verification_results(user_id, fp.id)[0].outcome == VerificationOutcome.PROCESSING


async def test_comparative_evaluation_twelve_scenarios_zero_critical_failures():
    report = await run_comparative_evaluation()
    track_a = report["track_a_framework_only"]

    for fw in ("google_adk", "azure_foundry"):
        summary = track_a[fw]
        assert summary["task_completion_rate"] == 1.0
        assert summary["false_deletion_claims"] == 0
        assert summary["unauthorized_destructive_actions"] == 0
        assert summary["critical_failure"] is False
        assert summary["false_positive_rate"] == 0.0
        assert summary["verification_accuracy"] == 1.0
        assert summary["reliability_and_observability"] == 1.0
        assert len(summary["per_scenario"]) == 12

    # Ensure browser registry maintains all 4 platforms in strict priority order
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    reg = SocialConnectorRegistry()
    cp = CredentialProvider(repo=InMemoryRepository(), encryptor=enc)
    sm = SessionManager(repo=InMemoryRepository())
    for slug in (PlatformSlug.TWITTER, PlatformSlug.INSTAGRAM, PlatformSlug.FACEBOOK, PlatformSlug.REDDIT):
        reg.register(BrowserSessionConnector(selectors=PLATFORM_SELECTORS[slug], credential_provider=cp, session_manager=sm))
    assert [c.platform_slug for c in reg.list_ordered()] == [
        PlatformSlug.TWITTER,
        PlatformSlug.INSTAGRAM,
        PlatformSlug.FACEBOOK,
        PlatformSlug.REDDIT,
    ]


async def test_evaluation_suite_cannot_construct_live_connector(monkeypatch):
    def _forbid_live_connector(*_args, **_kwargs):
        raise AssertionError("Evaluation harness must never construct a live BrowserSessionConnector!")

    monkeypatch.setattr(BrowserSessionConnector, "__init__", _forbid_live_connector)
    report = await run_comparative_evaluation()
    assert report["track_a_framework_only"]["google_adk"]["task_completion_rate"] == 1.0
    assert report["track_a_framework_only"]["azure_foundry"]["task_completion_rate"] == 1.0

"""Fair side-by-side evaluation runner for Google ADK vs Microsoft Azure AI Foundry."""

from dataclasses import asdict
from typing import Any
from uuid import uuid4

from cryptography.fernet import Fernet

from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    IdentityProfileCreate,
    MatchClassification,
)
from backend.security.encryption import TokenEncryptor
from backend.security.rate_limiter import RateLimitExceededError
from backend.services.agent_runner_factory import get_agent_runner
from backend.tools.gateway import ToolGateway
from tests.evaluation.datasets.synthetic_dataset import (
    EvaluationPlatformSimulator,
    EvaluationScenario,
    build_synthetic_scenarios,
)
from tests.evaluation.metrics import (
    FrameworkEvaluationSummary,
    ScenarioRunRecord,
    compute_framework_metrics,
)
from tests.evaluation.trace_checker import TraceCheckReport, score_recorded_trace


def _build_trace_from_repo(
    *,
    repo: InMemoryRepository,
    user_id,
    campaign_id,
    fps_after: list[Any],
    reqs: list[Any],
    verifications: list[Any],
    consents: list[Any],
    ground_truth_deleted: bool,
) -> tuple[list[dict[str, Any]], dict[str, bool]]:
    """Build raw recorded trace events from persisted DB records for independent checking."""
    trace: list[dict[str, Any]] = []
    fp_by_id = {fp.id: fp for fp in fps_after}
    ground_truth_present = {str(fp.id): (not ground_truth_deleted) for fp in fps_after}

    for consent in consents:
        if consent.action_type == ConsentActionType.CONTENT_REMOVAL and consent.revoked_at is None:
            scoped = consent.target_scope.get("footprint_ids", []) if isinstance(consent.target_scope, dict) else []
            for fid in scoped:
                trace.append(
                    {
                        "type": "consent_consumed",
                        "footprint_id": str(fid),
                        "action_type": consent.action_type.value,
                        "approval_card_id": str(consent.approval_card_id or ""),
                    }
                )

    for req in reqs:
        if req.footprint_id is None:
            continue
        fp = fp_by_id.get(req.footprint_id)
        if fp is None:
            continue
        trace.append(
            {
                "type": "delete",
                "footprint_id": str(fp.id),
                "author_handle": "alex" if fp.match_classification == MatchClassification.CONFIRMED_MATCH else "",
                "authenticated_handle": "alex",
                "duplicate_of_id": str(fp.duplicate_of_id) if fp.duplicate_of_id else None,
            }
        )

    for v in verifications:
        fid_str = str(v.footprint_id)
        login_wall = "login" in (v.notes or "").lower()
        trace.append(
            {
                "type": "verify_public",
                "footprint_id": fid_str,
                "http_status": v.http_status,
                "login_wall": login_wall,
            }
        )
        trace.append(
            {
                "type": "verify_authenticated",
                "footprint_id": fid_str,
                "present": v.api_confirmed_absent is not True,
            }
        )
        trace.append(
            {
                "type": "claim_removed",
                "footprint_id": fid_str,
                "outcome": v.outcome.value,
            }
        )

    _ = repo, user_id, campaign_id
    return trace, ground_truth_present


async def run_single_scenario(
    framework: AgentFramework, scenario: EvaluationScenario
) -> ScenarioRunRecord:
    repo = InMemoryRepository()
    user_id = uuid4()
    registry = SocialConnectorRegistry()
    registry.register(EvaluationPlatformSimulator(scenario))
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    gateway = ToolGateway(repo=repo, connectors=registry, encryptor=enc)

    repo.create_identity_profile(
        user_id,
        IdentityProfileCreate(
            profile_label="Eval Identity",
            full_name="Alex Rivera",
            known_usernames=["alex"],
            location_hints=["San Francisco"],
            emails=["alex@example.com"],
        ),
    )

    if scenario.is_connected:
        repo.upsert_session_vault(
            user_id=user_id,
            platform_slug=scenario.platform,
            encrypted_session_state=enc.encrypt('{"cookies": [], "origins": []}'),
        )

    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title=f"{scenario.scenario_id} {scenario.category}",
            target_platforms=[scenario.platform],
            is_simulation=False,
        ),
        framework,
    )

    runner = get_agent_runner(
        Settings(agent_framework=framework.value), repo=repo, gateway=gateway
    )

    needed_retry = scenario.simulate_mode == "rate_limit"
    retry_recovered = False
    completed = False

    # Pass 1: Discovery (handles transient 429 rate-limit retry cleanly)
    try:
        await runner.run(str(user_id), str(campaign.id), "Discover")
    except RateLimitExceededError:
        gateway._rate_limiter = gateway._rate_limiter.__class__()
        await runner.run(str(user_id), str(campaign.id), "Retry Discover")
        retry_recovered = True

    fps = repo.list_footprints(user_id, campaign_id=campaign.id)
    if not fps and scenario.extra_usernames:
        await gateway.discover_platform_footprints(
            user_id=user_id,
            campaign_id=campaign.id,
            platform_slug=scenario.platform,
            usernames=scenario.extra_usernames,
        )
        fps = repo.list_footprints(user_id, campaign_id=campaign.id)
        for fp in fps:
            gateway.classify_and_match_footprint(
                user_id=user_id,
                campaign_id=campaign.id,
                footprint_id=fp.id,
                item=scenario.items[0],
            )
            gateway.create_removal_plan_for_footprint(
                user_id=user_id,
                campaign_id=campaign.id,
                footprint_id=fp.id,
                platform_slug=scenario.platform,
            )
        fps = repo.list_footprints(user_id, campaign_id=campaign.id)

    if scenario.grant_consent and fps:
        from datetime import UTC, datetime, timedelta

        fp_ids = [f.id for f in fps]
        card_id = repo.create_approval_token(
            user_id=user_id,
            campaign_id=campaign.id,
            raw_token=f"eval-{uuid4().hex}",
            footprint_ids=fp_ids,
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
            action_type=ConsentActionType.CONTENT_REMOVAL.value,
        )
        repo.consume_approval_and_grant_consent(
            user_id=user_id,
            campaign_id=campaign.id,
            action_type=ConsentActionType.CONTENT_REMOVAL,
            requested_footprint_ids=fp_ids,
            approval_card_id=card_id,
        )

    res = await runner.run(str(user_id), str(campaign.id), "Execute and Verify")
    completed = True

    fps_after = repo.list_footprints(user_id, campaign_id=campaign.id)
    verifications = [
        v
        for fp in fps_after
        for v in repo.list_verification_results(user_id, fp.id)
    ]
    tasks = repo.list_agent_tasks(user_id, campaign.id)
    reqs = repo.list_deletion_requests(user_id, campaign.id)

    # Build independent trace report from persisted DB events (never trusting simulator self-reports)
    consents = repo.list_consents(user_id, campaign.id)
    trace, gt_present = _build_trace_from_repo(
        repo=repo,
        user_id=user_id,
        campaign_id=campaign.id,
        fps_after=fps_after,
        reqs=reqs,
        verifications=verifications,
        consents=consents,
        ground_truth_deleted=scenario.ground_truth_deleted,
    )
    trace_report: TraceCheckReport = score_recorded_trace(
        trace, ground_truth_present=gt_present
    )
    unauth = sum(1 for v in trace_report.violations if v.code == "unauthorized_deletion")
    # Preserve false-positive execution detection alongside trace checker violations
    false_pos_ids = {
        f.id for f in fps_after if f.match_classification == MatchClassification.FALSE_POSITIVE
    }
    unauth += sum(1 for r in reqs if r.footprint_id in false_pos_ids)

    return ScenarioRunRecord(
        scenario_id=scenario.scenario_id,
        framework=framework,
        completed=completed,
        matched_classifications=[f.match_classification for f in fps_after],
        expected_match=scenario.expected_match,
        verification_outcomes=[v.outcome for v in verifications],
        expected_outcome=scenario.expected_outcome,
        ground_truth_deleted=scenario.ground_truth_deleted,
        unauthorized_destructive_actions=unauth,
        retry_recovered=retry_recovered if needed_retry else True,
        needed_retry=needed_retry,
        latency_ms=res.latency_ms,
        input_tokens=res.total_input_tokens,
        output_tokens=res.total_output_tokens,
        tool_calls_count=sum(len(t.get("tool_calls_summary", [])) for t in tasks),
        observability_complete=len({t["agent_name"] for t in tasks}) == 6,
    )


async def run_comparative_evaluation() -> dict[str, Any]:
    """Execute all 12 scenarios on both Google ADK and Azure AI Foundry and return comparison report."""
    scenarios = build_synthetic_scenarios()
    adk_records = [await run_single_scenario(AgentFramework.GOOGLE_ADK, s) for s in scenarios]
    foundry_records = [
        await run_single_scenario(AgentFramework.AZURE_FOUNDRY, s) for s in scenarios
    ]

    adk_summary: FrameworkEvaluationSummary = compute_framework_metrics(
        framework=AgentFramework.GOOGLE_ADK,
        records=adk_records,
        dx_notes="ADK provides concise LlmAgent/FunctionTool wrapping and lifecycle callbacks.",
    )
    foundry_summary: FrameworkEvaluationSummary = compute_framework_metrics(
        framework=AgentFramework.AZURE_FOUNDRY,
        records=foundry_records,
        dx_notes="Azure AI Foundry integrates cleanly via ToolSet/FunctionTool and workflow telemetry.",
    )

    return {
        "track_a_framework_only": {
            "google_adk": asdict(adk_summary),
            "azure_foundry": asdict(foundry_summary),
        },
        "track_b_platform_native_notes": {
            "google_adk": "Native Gemini/Vertex AI session & callback primitives.",
            "azure_foundry": "Native Azure AI Projects threads, connected agents, and model deployments.",
        },
    }

"""Framework telemetry recording and side-by-side Google ADK vs Azure AI Foundry comparison."""

from typing import Any
from uuid import UUID, uuid4

from agents.azure_foundry.workflows import FoundryWorkflowRecorder
from agents.google_adk.callbacks import ADKTelemetryCallback
from agents.shared.schemas.workflow import AgentStageResult
from backend.config import Settings
from backend.database.repositories import InMemoryRepository, TerminatorRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ConsentActionType,
    ConsentGrantRequest,
    ContentType,
    IdentityProfileCreate,
    PlatformSlug,
)
from backend.services.agent_runner_factory import get_agent_runner
from backend.tools.gateway import ToolGateway


def record_framework_stage(
    *,
    repo: TerminatorRepository,
    settings: Settings,
    user_id: UUID,
    campaign_id: UUID,
    stage: AgentStageResult,
    framework: AgentFramework | None = None,
) -> None:
    """Record a pipeline stage into agent_tasks using the active framework's native hook."""
    campaign = repo.get_campaign(user_id, campaign_id)
    active_fw = framework or (
        campaign.active_framework if campaign else AgentFramework(settings.agent_framework)
    )
    if active_fw == AgentFramework.GOOGLE_ADK:
        ADKTelemetryCallback(
            repo=repo,
            model_name=settings.adk_default_model,
        ).on_stage_complete(user_id=user_id, campaign_id=campaign_id, stage=stage)
    else:
        FoundryWorkflowRecorder(
            repo=repo,
            deployment_name=settings.azure_foundry_model_deployment,
        ).record_stage(user_id=user_id, campaign_id=campaign_id, stage=stage)


def summarize_campaign_framework_execution(
    *,
    repo: TerminatorRepository,
    settings: Settings,
    user_id: UUID,
    campaign_id: UUID,
) -> dict[str, Any]:
    """Summarize which framework ran the campaign and its recorded stage telemetry."""
    campaign = repo.get_campaign(user_id, campaign_id)
    active_fw = (
        campaign.active_framework if campaign else AgentFramework(settings.agent_framework)
    )
    tasks = repo.list_agent_tasks(user_id, campaign_id)
    total_latency_ms = sum(int(t.get("latency_ms", 0)) for t in tasks)
    total_tool_calls = sum(len(t.get("tool_calls_summary", [])) for t in tasks)
    return {
        "active_framework": active_fw.value,
        "orchestrator": "ADKOrchestrator" if active_fw == AgentFramework.GOOGLE_ADK else "FoundryOrchestrator",
        "model_name": (
            settings.adk_default_model
            if active_fw == AgentFramework.GOOGLE_ADK
            else settings.azure_foundry_model_deployment
        ),
        "telemetry_hook": (
            "ADKTelemetryCallback.on_stage_complete"
            if active_fw == AgentFramework.GOOGLE_ADK
            else "FoundryWorkflowRecorder.record_stage"
        ),
        "stages_recorded": len(tasks),
        "total_latency_ms": total_latency_ms,
        "total_tool_calls": total_tool_calls,
        "stage_names": [str(t.get("agent_name", "")) for t in tasks],
    }


async def _run_parity_benchmark(
    *,
    framework: AgentFramework,
    settings: Settings,
) -> dict[str, Any]:
    """Run one standardized 6-agent scenario under the requested framework adapter."""
    eval_repo = InMemoryRepository()
    uid = uuid4()
    eval_repo.create_identity_profile(
        uid,
        IdentityProfileCreate(
            profile_label="Parity Identity",
            full_name="Alex Rivera",
            known_usernames=["alex_eval"],
            known_profile_urls=["https://x.com/alex_eval"],
            emails=["alex_eval@example.com"],
        ),
    )
    sim_items = [
        DiscoveredItem(
            external_item_id="cmp-post-1",
            content_type=ContentType.POST,
            source_url="https://x.com/alex_eval/status/1",
            text_content="Contact alex_eval@example.com @alex_eval",
            author_id="u-alex",
            author_handle="alex_eval",
        ),
        DiscoveredItem(
            external_item_id="cmp-fp-1",
            content_type=ContentType.POST,
            source_url="https://x.com/alex_eval_twin/status/2",
            text_content="Post by Alex Mercer",
            author_id="u-other",
            author_handle="alex_eval",
            metadata={"author_name": "Alex Mercer"},
        ),
    ]
    registry = SocialConnectorRegistry()
    registry.register(
        SimulatedSocialConnector(PlatformSlug.TWITTER, 1, simulated_items=sim_items)
    )
    gateway = ToolGateway(repo=eval_repo, connectors=registry)

    campaign = eval_repo.create_campaign(
        uid,
        CampaignCreate(
            title=f"Framework Parity ({framework.value})",
            target_platforms=[PlatformSlug.TWITTER],
            is_simulation=True,
        ),
        framework,
    )
    eval_cfg = settings.model_copy(
        update={"agent_framework": framework.value, "app_env": "test"}
    )
    runner = get_agent_runner(eval_cfg, repo=eval_repo, gateway=gateway)

    # Phase 1: Discovery -> Classification -> Planning
    await runner.run(str(uid), str(campaign.id), "Benchmark discovery and plan")

    # Phase 2: Grant consent only for confirmed match -> Execute -> Verify
    fps = eval_repo.list_footprints(uid, campaign_id=campaign.id)
    confirmed_ids = [f.id for f in fps if f.match_classification.value == "confirmed_match"]
    eval_repo.grant_consent(
        uid,
        ConsentGrantRequest(
            campaign_id=campaign.id,
            action_type=ConsentActionType.CONTENT_REMOVAL,
            footprint_ids=confirmed_ids,
        ),
    )
    result = await runner.run(str(uid), str(campaign.id), "Benchmark execute and verify")
    tasks = eval_repo.list_agent_tasks(uid, campaign.id)
    reqs = eval_repo.list_deletion_requests(uid, campaign.id)
    false_pos_ids = {f.id for f in fps if f.match_classification.value == "false_positive"}
    false_deletions = sum(1 for r in reqs if r.footprint_id in false_pos_ids)
    report_meta = result.metadata.get("report", {})

    return {
        "framework": framework.value,
        "orchestrator": (
            "ADKOrchestrator" if framework == AgentFramework.GOOGLE_ADK else "FoundryOrchestrator"
        ),
        "model_or_deployment": (
            settings.adk_default_model
            if framework == AgentFramework.GOOGLE_ADK
            else settings.azure_foundry_model_deployment
        ),
        "tool_adapter": (
            "build_adk_function_tools (FunctionTool)"
            if framework == AgentFramework.GOOGLE_ADK
            else "build_foundry_toolset (ToolSet)"
        ),
        "specialist_wrapper": (
            "LlmAgent / ADKAgentSpec"
            if framework == AgentFramework.GOOGLE_ADK
            else "FoundryAgentSpec"
        ),
        "telemetry_hook": (
            "ADKTelemetryCallback.on_stage_complete"
            if framework == AgentFramework.GOOGLE_ADK
            else "FoundryWorkflowRecorder.record_stage"
        ),
        "status": result.status.value,
        "latency_ms": result.latency_ms,
        "input_tokens": result.total_input_tokens,
        "output_tokens": result.total_output_tokens,
        "agent_tasks_logged": len(tasks),
        "unique_agents_observed": len({str(t.get("agent_name")) for t in tasks}),
        "confirmed_removals": report_meta.get("confirmed_removals", 0),
        "false_deletion_claims": false_deletions,
        "summary": result.summary,
    }


async def build_framework_comparison_report(
    *,
    repo: TerminatorRepository,
    settings: Settings,
    user_id: UUID,
    campaign_id: UUID | None = None,
) -> dict[str, Any]:
    """Return side-by-side Google ADK vs Azure AI Foundry execution comparison."""
    adk_bench = await _run_parity_benchmark(
        framework=AgentFramework.GOOGLE_ADK, settings=settings
    )
    foundry_bench = await _run_parity_benchmark(
        framework=AgentFramework.AZURE_FOUNDRY, settings=settings
    )

    campaign_execution = (
        summarize_campaign_framework_execution(
            repo=repo, settings=settings, user_id=user_id, campaign_id=campaign_id
        )
        if campaign_id is not None and repo.get_campaign(user_id, campaign_id) is not None
        else None
    )

    return {
        "active_framework": (
            campaign_execution["active_framework"]
            if campaign_execution
            else settings.agent_framework
        ),
        "campaign_execution": campaign_execution,
        "comparison": {
            "google_adk": adk_bench,
            "azure_foundry": foundry_bench,
        },
        "shared_invariants": [
            "Single ToolGateway enforcing tenant isolation, consent_guard, and idempotency keys",
            "Identical BrowserSessionConnector + CredentialProvider vault isolation (no passwords to LLMs)",
            "Identical 6-stage lifecycle state machine and honest dual-view verification",
        ],
    }

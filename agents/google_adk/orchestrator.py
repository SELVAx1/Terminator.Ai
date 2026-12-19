"""Google ADK Orchestrator coordinating the 6 specialized Terminator agents."""

import time
from uuid import UUID

from agents.google_adk.agents.specialists import build_adk_specialists
from agents.google_adk.callbacks import ADKTelemetryCallback
from agents.google_adk.tools import build_adk_function_tools
from agents.shared.orchestration.llm_adapter import run_live_advisory
from agents.shared.orchestration.pipeline import SharedAgentToolSet
from agents.shared.prompts.loader import load_agent_prompt
from agents.shared.schemas.workflow import AgentStageResult, CampaignConsolidatedReport
from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import AgentFramework, PlatformSlug


class ADKOrchestrator:
    """Coordinates Discovery -> Classification -> Planning -> Execution -> Verification via ADK."""

    def __init__(
        self,
        *,
        toolset: SharedAgentToolSet,
        repo: TerminatorRepository,
        model_name: str = "gemini-2.5-pro",
    ) -> None:
        self.toolset = toolset
        self.repo = repo
        self.model_name = model_name
        self.instruction = load_agent_prompt("orchestrator")
        self.tools = build_adk_function_tools(toolset)
        self.specialists = build_adk_specialists(model_name, self.tools)
        self.callbacks = ADKTelemetryCallback(repo=repo, model_name=model_name)

    async def execute_campaign(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        usernames: list[str] | None = None,
        profile_urls: list[str] | None = None,
    ) -> CampaignConsolidatedReport:
        t0 = time.perf_counter()
        campaign = self.repo.get_campaign(user_id, campaign_id)
        if campaign is None:
            raise ValueError(f"Campaign {campaign_id} not found for user {user_id}.")

        platforms = [PlatformSlug(s) for s in campaign.target_platforms]
        profiles = self.repo.list_identity_profiles(user_id)
        hint_usernames = usernames or [u for p in profiles for u in p.known_usernames]
        hint_urls = profile_urls or [u for p in profiles for u in p.known_profile_urls]

        stages: list[AgentStageResult] = []

        discovered, st_disc = await self.toolset.run_discovery_stage(
            user_id=user_id,
            campaign_id=campaign_id,
            platforms=platforms,
            usernames=hint_usernames,
            profile_urls=hint_urls,
        )
        stages.append(st_disc)
        self.callbacks.on_stage_complete(user_id=user_id, campaign_id=campaign_id, stage=st_disc)

        classified, st_cls = self.toolset.run_classification_stage(
            user_id=user_id, campaign_id=campaign_id, discovered=discovered
        )
        stages.append(st_cls)
        self.callbacks.on_stage_complete(user_id=user_id, campaign_id=campaign_id, stage=st_cls)

        planned, st_plan = self.toolset.run_planning_stage(
            user_id=user_id, campaign_id=campaign_id, classified=classified
        )
        stages.append(st_plan)
        self.callbacks.on_stage_complete(user_id=user_id, campaign_id=campaign_id, stage=st_plan)

        executed, st_exec = await self.toolset.run_execution_stage(
            user_id=user_id, campaign_id=campaign_id, planned=planned
        )
        stages.append(st_exec)
        self.callbacks.on_stage_complete(user_id=user_id, campaign_id=campaign_id, stage=st_exec)

        verifications, st_ver = await self.toolset.run_verification_stage(
            user_id=user_id, campaign_id=campaign_id, executed=executed
        )
        stages.append(st_ver)
        self.callbacks.on_stage_complete(user_id=user_id, campaign_id=campaign_id, stage=st_ver)

        advisory = await run_live_advisory(
            framework=AgentFramework.GOOGLE_ADK,
            model_name=self.model_name,
            system_instruction=self.instruction,
            prompt=(
                f"Summarize campaign execution cleanly in 2 sentences: discovered={len(discovered)}, "
                f"planned={len(planned)}, executed={len(executed)}, verified={len(verifications)}."
            ),
        )
        orch_latency = max(1, int((time.perf_counter() - t0) * 1000))
        orch_stage = AgentStageResult(
            agent_name="orchestrator",
            metadata={"execution_architecture": "shared_pipeline_with_provider_adapter"},
            input_tokens=advisory.input_tokens,
            output_tokens=advisory.output_tokens,
            latency_ms=orch_latency,
            tool_calls=[
                {
                    "tool": "consolidate_report",
                    "stages": len(stages),
                    "sdk": advisory.sdk_name,
                }
            ],
            summary=advisory.text or "Orchestrated all 5 specialist agents via Google ADK adapter.",
        )
        stages.append(orch_stage)
        self.callbacks.on_stage_complete(user_id=user_id, campaign_id=campaign_id, stage=orch_stage)

        return self.toolset.consolidate_report(
            user_id=user_id,
            campaign_id=campaign_id,
            framework=AgentFramework.GOOGLE_ADK,
            stage_results=stages,
            verifications=verifications,
        )

"""Azure AI Foundry workflow & thread run telemetry recorder."""

from uuid import UUID

from agents.shared.schemas.workflow import AgentStageResult
from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import AgentFramework


class FoundryWorkflowRecorder:
    """Records Foundry agent/workflow stage telemetry to agent_tasks."""

    def __init__(self, *, repo: TerminatorRepository, deployment_name: str) -> None:
        self._repo = repo
        self._deployment_name = deployment_name

    def record_stage(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        stage: AgentStageResult,
    ) -> None:
        self._repo.record_agent_task(
            user_id=user_id,
            campaign_id=campaign_id,
            framework=AgentFramework.AZURE_FOUNDRY,
            agent_name=stage.agent_name,
            model_name=self._deployment_name,
            status=stage.status,
            input_tokens=stage.input_tokens,
            output_tokens=stage.output_tokens,
            latency_ms=stage.latency_ms,
            tool_calls_summary=stage.tool_calls,
            error_message=stage.error_message,
        )

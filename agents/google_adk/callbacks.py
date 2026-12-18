"""Google ADK lifecycle callbacks recording telemetry to agent_tasks."""

from uuid import UUID

from agents.shared.schemas.workflow import AgentStageResult
from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import AgentFramework


class ADKTelemetryCallback:
    """Captures stage execution metrics from Google ADK agents into agent_tasks."""

    def __init__(self, *, repo: TerminatorRepository, model_name: str) -> None:
        self._repo = repo
        self._model_name = model_name

    def on_stage_complete(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        stage: AgentStageResult,
    ) -> None:
        self._repo.record_agent_task(
            user_id=user_id,
            campaign_id=campaign_id,
            framework=AgentFramework.GOOGLE_ADK,
            agent_name=stage.agent_name,
            model_name=self._model_name,
            status=stage.status,
            input_tokens=stage.input_tokens,
            output_tokens=stage.output_tokens,
            latency_ms=stage.latency_ms,
            tool_calls_summary=stage.tool_calls,
            error_message=stage.error_message,
        )

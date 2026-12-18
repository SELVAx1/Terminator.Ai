"""Azure AI Foundry AgentRunner adapter implementing the shared AgentRunner contract."""

from uuid import UUID

from agents.azure_foundry.orchestrator import FoundryOrchestrator
from agents.shared.contracts.runner import AgentRunner, AgentRunResult
from agents.shared.orchestration.pipeline import SharedAgentToolSet
from backend.database.repositories import InMemoryRepository, TerminatorRepository
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import AgentFramework, LifecycleStatus
from backend.tools.gateway import ToolGateway


class AzureFoundryRunner(AgentRunner):
    framework = AgentFramework.AZURE_FOUNDRY

    def __init__(
        self,
        *,
        repo: TerminatorRepository | None = None,
        gateway: ToolGateway | None = None,
        deployment_name: str = "gpt-4.1",
    ) -> None:
        self._repo = repo or InMemoryRepository()
        self._gateway = gateway or ToolGateway(
            repo=self._repo, connectors=SocialConnectorRegistry()
        )
        self._deployment_name = deployment_name
        self._orchestrator = FoundryOrchestrator(
            toolset=SharedAgentToolSet(gateway=self._gateway, repo=self._repo),
            repo=self._repo,
            deployment_name=deployment_name,
        )

    async def run(self, user_id: str, campaign_id: str, message: str) -> AgentRunResult:
        uid = UUID(user_id)
        cid = UUID(campaign_id)
        campaign = self._repo.get_campaign(uid, cid)
        if campaign is None:
            return AgentRunResult(
                framework=self.framework,
                campaign_id=cid,
                user_id=uid,
                status=LifecycleStatus.FAILED,
                summary=f"Campaign {campaign_id} not found.",
            )

        report = await self._orchestrator.execute_campaign(user_id=uid, campaign_id=cid)
        total_in = sum(s.input_tokens for s in report.stage_results)
        total_out = sum(s.output_tokens for s in report.stage_results)
        total_ms = sum(s.latency_ms for s in report.stage_results)

        return AgentRunResult(
            framework=self.framework,
            campaign_id=cid,
            user_id=uid,
            status=report.status,
            summary=(
                f"Azure Foundry completed: discovered={report.total_discovered}, "
                f"confirmed_matches={report.confirmed_matches}, "
                f"confirmed_removals={report.confirmed_removals}, "
                f"guided_actions={report.guided_user_actions}."
            ),
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            latency_ms=total_ms,
            metadata={"report": report.model_dump(mode="json"), "message": message},
        )

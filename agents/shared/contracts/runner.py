"""Shared AgentRunner contract and execution result models."""

from abc import ABC, abstractmethod
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from backend.schemas.domain import AgentFramework, LifecycleStatus


class AgentRunResult(BaseModel):
    """Canonical output returned by both GoogleADKRunner and AzureFoundryRunner."""

    framework: AgentFramework
    campaign_id: UUID
    user_id: UUID
    status: LifecycleStatus
    summary: str
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    latency_ms: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentRunner(ABC):
    """Common agent execution interface implemented by Google ADK and Azure AI Foundry."""

    framework: AgentFramework

    @abstractmethod
    async def run(self, user_id: str, campaign_id: str, message: str) -> AgentRunResult:
        """Execute or advance a campaign workflow using the configured framework."""
        raise NotImplementedError

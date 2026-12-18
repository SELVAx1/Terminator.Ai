"""Strict Pydantic schemas passed between the 6 Terminator agents."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from backend.schemas.domain import AgentFramework, LifecycleStatus


class AgentStageResult(BaseModel):
    agent_name: str
    status: str = "completed"
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    error_message: str | None = None


class AgentTaskRecord(BaseModel):
    id: UUID
    user_id: UUID
    campaign_id: UUID
    framework: AgentFramework
    agent_name: str
    model_name: str
    status: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    tool_calls_summary: list[dict[str, Any]] = Field(default_factory=list)
    error_message: str | None = None
    started_at: datetime
    completed_at: datetime | None = None


class CampaignConsolidatedReport(BaseModel):
    campaign_id: UUID
    framework: AgentFramework
    status: LifecycleStatus
    total_discovered: int = 0
    confirmed_matches: int = 0
    possible_matches: int = 0
    false_positives: int = 0
    supported_executions: int = 0
    guided_user_actions: int = 0
    confirmed_removals: int = 0
    publicly_inaccessible: int = 0
    inconclusive: int = 0
    still_publicly_available: int = 0
    stage_results: list[AgentStageResult] = Field(default_factory=list)

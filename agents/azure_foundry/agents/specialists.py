"""Azure AI Foundry specialist agent definitions."""

from dataclasses import dataclass
from typing import Any

from agents.shared.prompts.loader import load_agent_prompt

SPECIALIST_AGENT_NAMES: tuple[str, ...] = (
    "discovery",
    "classification",
    "privacy_planning",
    "deletion_execution",
    "verification",
)


@dataclass(frozen=True)
class FoundryAgentSpec:
    name: str
    deployment_name: str
    instructions: str
    toolset: Any = None


def build_foundry_specialists(
    deployment_name: str, toolset: Any
) -> dict[str, FoundryAgentSpec]:
    """Define the 5 Azure AI Foundry specialist agents from shared prompts."""
    return {
        name: FoundryAgentSpec(
            name=f"terminator-{name}",
            deployment_name=deployment_name,
            instructions=load_agent_prompt(name),
            toolset=toolset,
        )
        for name in SPECIALIST_AGENT_NAMES
    }

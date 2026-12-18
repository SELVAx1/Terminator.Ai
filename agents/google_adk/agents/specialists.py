"""Google ADK specialist agent definitions."""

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
class ADKAgentSpec:
    name: str
    model: str
    instruction: str
    sdk_agent: Any = None


def build_adk_specialists(model_name: str, tools: list[Any]) -> dict[str, ADKAgentSpec]:
    """Instantiate Google ADK LlmAgent specialists when SDK is installed, else specs."""
    specs: dict[str, ADKAgentSpec] = {}
    try:
        from google.adk.agents import LlmAgent  # type: ignore[import-not-found]
    except ImportError:
        LlmAgent = None  # type: ignore[assignment]

    for name in SPECIALIST_AGENT_NAMES:
        instruction = load_agent_prompt(name)
        sdk_agent = (
            LlmAgent(
                name=f"terminator_{name}",
                model=model_name,
                instruction=instruction,
                tools=tools,
            )
            if LlmAgent is not None
            else None
        )
        specs[name] = ADKAgentSpec(
            name=name,
            model=model_name,
            instruction=instruction,
            sdk_agent=sdk_agent,
        )
    return specs

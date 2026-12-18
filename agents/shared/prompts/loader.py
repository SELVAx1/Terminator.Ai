"""Loader for framework-independent agent system prompts."""

from functools import lru_cache
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent

AGENT_PROMPT_FILES: dict[str, str] = {
    "orchestrator": "orchestrator.md",
    "discovery": "discovery.md",
    "classification": "classification.md",
    "privacy_planning": "privacy_planning.md",
    "deletion_execution": "deletion_execution.md",
    "verification": "verification.md",
}


@lru_cache
def load_agent_prompt(agent_name: str) -> str:
    """Return the canonical system prompt for one of the 6 Terminator agents."""
    filename = AGENT_PROMPT_FILES.get(agent_name)
    if filename is None:
        raise ValueError(f"Unknown agent name: {agent_name}")
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8").strip()

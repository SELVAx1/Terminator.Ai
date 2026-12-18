"""Azure AI Foundry tool registration wrapping the shared ToolGateway."""

from collections.abc import Callable
from typing import Any

from agents.shared.orchestration.pipeline import SharedAgentToolSet


def build_foundry_tool_callables(toolset: SharedAgentToolSet) -> dict[str, Callable[..., Any]]:
    """Return canonical tool callables bound to the shared ToolGateway."""
    return {
        "discover_platform_footprints": toolset.gateway.discover_platform_footprints,
        "classify_and_match_footprint": toolset.gateway.classify_and_match_footprint,
        "detect_duplicates": toolset.gateway.detect_duplicates,
        "check_platform_capabilities": toolset.gateway.check_platform_capabilities,
        "retrieve_platform_policy": toolset.gateway.retrieve_platform_policy,
        "create_removal_plan_for_footprint": toolset.gateway.create_removal_plan_for_footprint,
        "execute_supported_content_removal": toolset.gateway.execute_supported_content_removal,
        "verify_footprint_removal": toolset.gateway.verify_footprint_removal,
    }


def build_foundry_toolset(toolset: SharedAgentToolSet) -> Any:
    """Wrap shared callables in azure.ai.agents ToolSet when azure-ai-projects is installed."""
    callables = build_foundry_tool_callables(toolset)
    try:
        from azure.ai.agents.models import (  # type: ignore[import-not-found]
            FunctionTool,
            ToolSet,
        )

        ft = FunctionTool(functions=set(callables.values()))
        ts = ToolSet()
        ts.add(ft)
        return ts
    except ImportError:
        return callables

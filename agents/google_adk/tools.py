"""Google ADK tool registration wrapping the shared ToolGateway."""

from collections.abc import Callable
from typing import Any

from agents.shared.orchestration.pipeline import SharedAgentToolSet


def build_adk_tool_callables(toolset: SharedAgentToolSet) -> dict[str, Callable[..., Any]]:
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


def build_adk_function_tools(toolset: SharedAgentToolSet) -> list[Any]:
    """Wrap shared callables as google.adk.tools.FunctionTool when google-adk is installed."""
    callables = build_adk_tool_callables(toolset)
    try:
        from google.adk.tools import FunctionTool  # type: ignore[import-not-found]

        return [FunctionTool(fn) for fn in callables.values()]
    except ImportError:
        return list(callables.values())

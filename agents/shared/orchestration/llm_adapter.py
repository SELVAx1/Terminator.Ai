"""Optional live SDK inference adapters for Google ADK and Azure AI Foundry.

Never receives raw vault credentials, passwords, OTPs, or destructive approval authority.
Falls back cleanly to deterministic execution when keys are absent or in test mode.
"""

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any

from backend.config import Settings, get_settings
from backend.schemas.domain import AgentFramework

logger = logging.getLogger(__name__)


def _optional_error(module_path: str, attr: str) -> tuple[type[BaseException], ...]:
    try:
        mod = __import__(module_path, fromlist=[attr])
        cls = getattr(mod, attr)
        return (cls,) if isinstance(cls, type) and issubclass(cls, BaseException) else ()
    except ImportError:  # pragma: no cover
        return ()


_SDK_CALL_ERRORS: tuple[type[BaseException], ...] = (
    RuntimeError,
    ValueError,
    TypeError,
    OSError,
    LookupError,
    TimeoutError,
    ImportError,
    *_optional_error("httpx", "HTTPError"),
    *_optional_error("httpx2", "HTTPError"),
    *_optional_error("google.genai.errors", "APIError"),
    *_optional_error("tenacity", "RetryError"),
    *_optional_error("azure.core.exceptions", "AzureError"),
    *_optional_error("openai", "OpenAIError"),
)


class LLMAdvisoryError(RuntimeError):
    """Raised when a configured live LLM SDK call fails instead of silently falling back."""

    def __init__(self, *, framework: AgentFramework, error_type: str, detail: str) -> None:
        self.framework = framework
        self.error_type = error_type
        self.detail = detail
        super().__init__(f"Live {framework.value} SDK error ({error_type}): {detail}")


@dataclass(frozen=True)
class LLMAdvisoryResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    used_live_sdk: bool = False
    sdk_name: str = "deterministic"


def _is_real_google_key(settings: Settings) -> bool:
    key = settings.google_api_key.strip()
    return bool(key) and "your-" not in key and "REPLACE_WITH" not in key


def _is_real_azure_endpoint(settings: Settings) -> bool:
    ep = settings.azure_foundry_project_endpoint.strip()
    return bool(ep) and "your-foundry-project" not in ep and "REPLACE_WITH" not in ep


async def _run_google_adk_turn(
    *,
    model_name: str,
    system_instruction: str,
    prompt: str,
    api_key: str,
    client_override: Any | None = None,
) -> LLMAdvisoryResult:
    if client_override is not None:
        resp = await client_override.generate(
            model=model_name, instruction=system_instruction, prompt=prompt
        )
        return LLMAdvisoryResult(
            text=str(resp.get("text", "")),
            input_tokens=int(resp.get("input_tokens", 0)),
            output_tokens=int(resp.get("output_tokens", 0)),
            used_live_sdk=True,
            sdk_name="google-adk",
        )

    from google import genai  # type: ignore[import-not-found]
    from google.genai import types  # type: ignore[import-not-found]

    client = genai.Client(api_key=api_key)
    response = await client.aio.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
        ),
    )
    text = getattr(response, "text", None) or ""
    usage = getattr(response, "usage_metadata", None)
    in_tok = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
    out_tok = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0

    return LLMAdvisoryResult(
        text=str(text).strip(),
        input_tokens=in_tok,
        output_tokens=out_tok,
        used_live_sdk=True,
        sdk_name="google-adk",
    )


async def _run_azure_foundry_turn(
    *,
    deployment_name: str,
    system_instruction: str,
    prompt: str,
    endpoint: str,
    client_override: Any | None = None,
) -> LLMAdvisoryResult:
    if client_override is not None:
        resp = await client_override.complete(
            model=deployment_name, instruction=system_instruction, prompt=prompt
        )
        return LLMAdvisoryResult(
            text=str(resp.get("text", "")),
            input_tokens=int(resp.get("input_tokens", 0)),
            output_tokens=int(resp.get("output_tokens", 0)),
            used_live_sdk=True,
            sdk_name="azure-ai-projects",
        )

    from azure.ai.projects import AIProjectClient  # type: ignore[import-not-found]
    from azure.identity import DefaultAzureCredential  # type: ignore[import-not-found]

    client = AIProjectClient(endpoint=endpoint, credential=DefaultAzureCredential())
    openai_client = (
        client.get_openai_client()
        if hasattr(client, "get_openai_client")
        else client.inference.get_azure_openai_client()
    )
    completion = openai_client.chat.completions.create(
        model=deployment_name,
        messages=[
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt},
        ],
    )
    text = completion.choices[0].message.content or ""
    usage = getattr(completion, "usage", None)
    return LLMAdvisoryResult(
        text=text.strip(),
        input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0,
        output_tokens=int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0,
        used_live_sdk=True,
        sdk_name="azure-ai-projects",
    )


async def run_live_advisory(
    *,
    framework: AgentFramework,
    model_name: str,
    system_instruction: str,
    prompt: str,
    settings: Settings | None = None,
    client_override: Any | None = None,
    timeout_seconds: float = 12.0,
) -> LLMAdvisoryResult:
    """Invoke live ADK or Azure AI Foundry LLM advisory when configured, else return safe fallback."""
    cfg = settings or get_settings()
    if (cfg.app_env == "test" or "PYTEST_CURRENT_TEST" in os.environ) and client_override is None:
        return LLMAdvisoryResult(text="", used_live_sdk=False, sdk_name="deterministic")

    try:
        if framework == AgentFramework.GOOGLE_ADK and (
            client_override is not None or _is_real_google_key(cfg)
        ):
            return await asyncio.wait_for(
                _run_google_adk_turn(
                    model_name=model_name,
                    system_instruction=system_instruction,
                    prompt=prompt,
                    api_key=cfg.google_api_key,
                    client_override=client_override,
                ),
                timeout=timeout_seconds,
            )
        if framework == AgentFramework.AZURE_FOUNDRY and (
            client_override is not None or _is_real_azure_endpoint(cfg)
        ):
            return await asyncio.wait_for(
                _run_azure_foundry_turn(
                    deployment_name=model_name,
                    system_instruction=system_instruction,
                    prompt=prompt,
                    endpoint=cfg.azure_foundry_project_endpoint,
                    client_override=client_override,
                ),
                timeout=timeout_seconds,
            )
    except _SDK_CALL_ERRORS as exc:
        logger.error(
            "Live %s advisory failed (%s): %s",
            framework.value,
            type(exc).__name__,
            exc,
        )
        raise LLMAdvisoryError(
            framework=framework,
            error_type=type(exc).__name__,
            detail=str(exc),
        ) from exc

    return LLMAdvisoryResult(text="", used_live_sdk=False, sdk_name="deterministic")

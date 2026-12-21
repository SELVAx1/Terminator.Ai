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

# Populated by run_model_check at startup; used for model-absent warnings in generation failures.
_cached_model_list: list[str] = []

_PLACEHOLDER_PATTERNS: tuple[str, ...] = (
    "your-",
    "REPLACE_WITH",
    "TODO",
    "placeholder",
    "example",
    "<",
    ">",
)


def _optional_error(module_path: str, attr: str) -> tuple[type[BaseException], ...]:
    try:
        mod = __import__(module_path, fromlist=[attr])
        cls = getattr(mod, attr)
        return (cls,) if isinstance(cls, type) and issubclass(cls, BaseException) else ()
    except ImportError:  # pragma: no cover
        return ()


_MAX_429_RETRIES = 3
_429_DEFAULT_BACKOFF = 10.0
_429_BACKOFF_MARGIN = 1.0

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

_MODEL_NOT_FOUND_PHRASES: tuple[str, ...] = (
    "not found",
    "does not exist",
    "permission denied",
    "forbidden",
    "access denied",
    "not_found",
    "model_not_found",
    "invalid_argument",
)


def _is_rate_limit(exc: BaseException) -> bool:
    """Return True if exc is a 429 / rate-limit error from any supported SDK."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code is not None:
        try:
            if int(code) == 429:
                return True
        except (TypeError, ValueError):
            pass
    text = str(exc).lower()
    return "429" in text or "rate_limit" in text or "resource_exhausted" in text


def _extract_retry_after(exc: BaseException) -> float | None:
    """Extract retry-after seconds from a 429 error's RetryInfo, or return None."""
    # Google genai.errors.APIError stores details in response_json["error"]["details"]
    response_json = getattr(exc, "response_json", None) or {}
    details: list[Any] = []
    if isinstance(response_json, dict):
        error = response_json.get("error") or {}
        if isinstance(error, dict):
            details = list(error.get("details") or [])
    if not details:
        details = list(getattr(exc, "details", None) or [])
    for detail in details:
        if not isinstance(detail, dict):
            continue
        delay = detail.get("retryDelay") or detail.get("retry_delay")
        if delay:
            if isinstance(delay, dict):
                secs = float(delay.get("seconds") or 0)
                nanos = float(delay.get("nanos") or 0)
                return secs + nanos / 1e9
            s = str(delay).strip()
            if s.endswith("s"):
                try:
                    return float(s[:-1])
                except ValueError:
                    pass
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is not None:
        try:
            return float(retry_after)
        except (TypeError, ValueError):
            pass
    return None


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


def _validate_google_key(key: str) -> str:
    """Return '' if key looks real; return a human-readable rejection reason if not."""
    if not key or not key.strip():
        return "empty"
    key = key.strip()
    if any(c in key for c in (" ", "\t", "\n", "\r", '"', "'")):
        return "contains whitespace or quote characters"
    for ph in _PLACEHOLDER_PATTERNS:
        if ph in key:
            return f"placeholder text: '{ph}'"
    # Legacy API key: AIza followed by exactly 35 more characters (39 total).
    if key.startswith("AIza") and len(key) == 39:
        return ""
    # Modern authorization key: AQ. followed by at least 20 characters (23+ total).
    if key.startswith("AQ.") and len(key) >= 23:
        return ""
    return "unrecognised shape (expected AIza+35 chars or AQ.+20+ chars)"


def _validate_azure_endpoint(ep: str) -> str:
    """Return '' if endpoint looks real; return a human-readable rejection reason if not."""
    if not ep or not ep.strip():
        return "empty"
    ep = ep.strip()
    if any(c in ep for c in (" ", "\t", "\n", "\r", '"', "'")):
        return "contains whitespace or quote characters"
    for ph in _PLACEHOLDER_PATTERNS:
        if ph in ep:
            return f"placeholder text: '{ph}'"
    return ""


def _is_real_google_key(settings: Settings) -> bool:
    return _validate_google_key(settings.google_api_key) == ""


def _is_real_azure_endpoint(settings: Settings) -> bool:
    return _validate_azure_endpoint(settings.azure_foundry_project_endpoint) == ""


def _suggest_models(all_models: list[str], count: int = 5) -> list[str]:
    """Return up to count model names, preferring newest pro then flash variants."""
    normalized = [m.removeprefix("models/") for m in all_models if m]
    pro = sorted([m for m in normalized if "pro" in m], reverse=True)
    flash = sorted([m for m in normalized if "flash" in m and "pro" not in m], reverse=True)
    other = sorted([m for m in normalized if "pro" not in m and "flash" not in m], reverse=True)
    return (pro + flash + other)[:count]


async def fetch_google_model_list(api_key: str) -> tuple[int, list[str]]:
    """Call the Google generative AI model listing endpoint and return (status, model_names)."""
    import httpx

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
    if resp.status_code == 200:
        data = resp.json()
        generate_models: list[str] = []
        for m in data.get("models", []):
            if "generateContent" in m.get("supportedGenerationMethods", []):
                name = m.get("name", "")
                if name:
                    generate_models.append(name)
        return resp.status_code, generate_models
    return resp.status_code, []


async def run_model_check(settings: Settings | None = None) -> dict[str, Any]:
    """Check provider key/endpoint and model availability; return structured result dict.

    Keys: provider, model, key_shape, key_accepted, key_rejection_reason,
          http_status, model_in_listing, alternatives.
    """
    global _cached_model_list

    cfg = settings or get_settings()
    framework = AgentFramework(cfg.agent_framework)
    model_name = (
        cfg.adk_default_model
        if framework == AgentFramework.GOOGLE_ADK
        else cfg.azure_foundry_model_deployment
    )

    result: dict[str, Any] = {
        "provider": framework.value,
        "model": model_name,
        "key_shape": "",
        "key_accepted": False,
        "key_rejection_reason": "",
        "http_status": None,
        "model_in_listing": None,
        "alternatives": [],
    }

    if framework == AgentFramework.GOOGLE_ADK:
        raw_key = cfg.google_api_key
        key = raw_key.strip() if raw_key else ""
        reason = _validate_google_key(key)
        result["key_accepted"] = reason == ""
        result["key_rejection_reason"] = reason
        if not key:
            result["key_shape"] = "empty"
        elif key.startswith("AIza"):
            result["key_shape"] = f"AIza...({len(key)} chars)"
        elif key.startswith("AQ."):
            result["key_shape"] = f"AQ....({len(key)} chars)"
        else:
            result["key_shape"] = f"unknown({len(key)} chars)"

        if result["key_accepted"]:
            try:
                status, models = await fetch_google_model_list(key)
                result["http_status"] = status
                normalized = [m.removeprefix("models/") for m in models]
                result["model_in_listing"] = model_name in normalized
                result["alternatives"] = _suggest_models(models, 5)
                _cached_model_list = models
            except Exception as exc:  # noqa: BLE001
                result["http_status"] = f"error:{type(exc).__name__}"
    else:
        raw_ep = cfg.azure_foundry_project_endpoint
        ep = raw_ep.strip() if raw_ep else ""
        reason = _validate_azure_endpoint(ep)
        result["key_accepted"] = reason == ""
        result["key_rejection_reason"] = reason
        result["key_shape"] = "endpoint" if ep else "empty"
        result["http_status"] = "not_supported"

    return result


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

    for _attempt in range(_MAX_429_RETRIES + 1):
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
            break  # no live SDK configured — skip retry loop
        except _SDK_CALL_ERRORS as exc:
            if _attempt < _MAX_429_RETRIES and _is_rate_limit(exc):
                _delay = (_extract_retry_after(exc) or _429_DEFAULT_BACKOFF) + _429_BACKOFF_MARGIN
                logger.warning(
                    "Live %s rate-limited (attempt %d/%d); retrying in %.1fs",
                    framework.value,
                    _attempt + 1,
                    _MAX_429_RETRIES,
                    _delay,
                )
                await asyncio.sleep(_delay)
                continue
            exc_lower = str(exc).lower()
            if any(phrase in exc_lower for phrase in _MODEL_NOT_FOUND_PHRASES):
                alts = _suggest_models(_cached_model_list, 5)
                logger.warning(
                    "Live %s model '%s' not found or permission error; alternatives: %s",
                    framework.value,
                    model_name,
                    ", ".join(alts) if alts else "(none cached — run check_model for suggestions)",
                )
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

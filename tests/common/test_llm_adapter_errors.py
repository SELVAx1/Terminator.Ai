"""Tests for Item 23: live LLM SDK errors raise typed LLMAdvisoryError instead of silently falling back."""

import pytest

from agents.shared.orchestration.llm_adapter import run_live_advisory
from backend.config import Settings
from backend.schemas.domain import AgentFramework


class _BrokenGoogleClient:
    async def generate(self, *, model: str, instruction: str, prompt: str):
        _ = model, instruction, prompt
        raise ValueError("API_KEY_INVALID: invalid API key provided")


@pytest.mark.asyncio
async def test_invalid_sdk_key_raises_typed_error_instead_of_empty_text():
    from agents.shared.orchestration.llm_adapter import LLMAdvisoryError

    settings = Settings(
        app_env="production",
        supabase_url="",
        supabase_service_role_key="",
        google_api_key="real-looking-invalid-key-12345",
    )
    with pytest.raises(LLMAdvisoryError) as exc_info:
        await run_live_advisory(
            framework=AgentFramework.GOOGLE_ADK,
            model_name="gemini-2.5-flash",
            system_instruction="sys",
            prompt="hello",
            settings=settings,
            client_override=_BrokenGoogleClient(),
        )
    assert "google_adk" in str(exc_info.value)
    assert "ValueError" in str(exc_info.value)

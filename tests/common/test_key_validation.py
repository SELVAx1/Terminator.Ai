"""Tests for key validation, model listing, and check_model diagnostic."""

from __future__ import annotations

import logging

import pytest

from agents.shared.orchestration.llm_adapter import (
    _validate_azure_endpoint,
    _validate_google_key,
    run_live_advisory,
)
from backend.config import Settings
from backend.schemas.domain import AgentFramework

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _settings(*, google_api_key: str = "", azure_ep: str = "", framework: str = "google_adk") -> Settings:
    return Settings(
        app_env="production",
        supabase_url="",
        supabase_service_role_key="",
        google_api_key=google_api_key,
        azure_foundry_project_endpoint=azure_ep,
        agent_framework=framework,  # type: ignore[arg-type]
    )


class _FakeGoogleClient:
    """Records calls and returns a fixed response."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def generate(self, *, model: str, instruction: str, prompt: str) -> dict:
        self.calls.append({"model": model, "instruction": instruction, "prompt": prompt})
        return {"text": "ok", "input_tokens": 1, "output_tokens": 1}


class _ModelNotFoundClient:
    async def generate(self, *, model: str, instruction: str, prompt: str) -> dict:
        raise ValueError("404 models/bad-model not found")


# ---------------------------------------------------------------------------
# Test 1: AQ-format key passes validation and reaches the SDK call
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_aq_format_key_passes_validation_and_reaches_sdk():
    # Exactly AQ. + 20 chars = 23 total — minimum valid modern key.
    aq_key = "AQ." + "x" * 20
    assert _validate_google_key(aq_key) == "", "AQ. key with 20+ body chars must be accepted"

    # Also check a longer key (typical real keys are much longer).
    aq_key_long = "AQ." + "A1b2C3d4E5f6G7h8I9j0K" * 3
    assert _validate_google_key(aq_key_long) == ""

    # Confirm it reaches the SDK when used with run_live_advisory and a client_override.
    client = _FakeGoogleClient()
    result = await run_live_advisory(
        framework=AgentFramework.GOOGLE_ADK,
        model_name="gemini-2.5-flash",
        system_instruction="sys",
        prompt="hello",
        settings=_settings(google_api_key=aq_key),
        client_override=client,
    )
    assert result.used_live_sdk is True
    assert result.text == "ok"
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "gemini-2.5-flash"


# ---------------------------------------------------------------------------
# Test 2: AIza-format key passes validation
# ---------------------------------------------------------------------------

def test_aiza_format_key_passes_validation():
    # Exactly AIza + 35 chars = 39 total.
    aiza_key = "AIza" + "A" * 35
    assert _validate_google_key(aiza_key) == "", "AIza key with exactly 35 suffix chars must be accepted"

    # Too short: AIza + 34 — must be rejected.
    short = "AIza" + "A" * 34
    reason = _validate_google_key(short)
    assert reason != "", f"Expected rejection for short AIza key, got: {reason!r}"

    # Too long: AIza + 36 — must be rejected.
    long_ = "AIza" + "A" * 36
    reason_long = _validate_google_key(long_)
    assert reason_long != "", f"Expected rejection for long AIza key, got: {reason_long!r}"


# ---------------------------------------------------------------------------
# Test 3: Empty and placeholder keys are rejected with distinct reasons
# ---------------------------------------------------------------------------

def test_empty_and_placeholder_keys_rejected_with_distinct_reasons():
    # Empty string
    empty_reason = _validate_google_key("")
    assert empty_reason == "empty", f"Expected 'empty', got {empty_reason!r}"

    # Whitespace-only
    ws_reason = _validate_google_key("   ")
    assert ws_reason == "empty", f"Expected 'empty' for whitespace, got {ws_reason!r}"

    # Contains whitespace inside
    ws_inside = _validate_google_key("AIza" + "A" * 35 + " extraspace")
    assert "whitespace" in ws_inside.lower(), f"Expected whitespace rejection, got {ws_inside!r}"

    # Placeholder patterns
    for ph in ("your-key-here", "REPLACE_WITH_KEY", "placeholder_key"):
        reason = _validate_google_key(ph)
        assert reason != "", f"Placeholder {ph!r} should be rejected"
        assert reason != "empty", f"Placeholder {ph!r} should not give 'empty' reason (got {reason!r})"
        assert reason != empty_reason, (
            f"Placeholder {ph!r} rejection reason should differ from 'empty', got {reason!r}"
        )

    # Azure endpoint validation — same categories
    assert _validate_azure_endpoint("") == "empty"
    assert _validate_azure_endpoint("   ") == "empty"
    assert "whitespace" in _validate_azure_endpoint("https://ep.azure.com with space").lower()
    for ph in ("your-foundry-project", "REPLACE_WITH"):
        r = _validate_azure_endpoint(f"https://{ph}.azure.com")
        assert r != "" and r != "empty", f"Azure placeholder {ph!r} gave unexpected reason: {r!r}"

    # Unrecognised shape (not AIza and not AQ.)
    unrecognised = _validate_google_key("ZZZnotavalidkey1234567890123456789")
    assert unrecognised not in ("", "empty"), f"Unrecognised shape should be rejected, got {unrecognised!r}"


# ---------------------------------------------------------------------------
# Test 4: Absent model logs WARNING with alternatives
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_absent_model_logs_warning_with_alternatives(caplog):
    # Inject a fake model list into the cache.
    import agents.shared.orchestration.llm_adapter as adapter_mod

    fake_models = [
        "models/gemini-2.5-pro",
        "models/gemini-2.5-flash",
        "models/gemini-2.0-pro",
        "models/gemini-2.0-flash",
        "models/gemini-1.5-pro",
        "models/text-embedding-004",
    ]
    original_cache = adapter_mod._cached_model_list
    adapter_mod._cached_model_list = fake_models

    try:
        with caplog.at_level(logging.WARNING), pytest.raises(Exception):  # noqa: B017
            await run_live_advisory(
                framework=AgentFramework.GOOGLE_ADK,
                model_name="gemini-99-does-not-exist",
                system_instruction="sys",
                prompt="hello",
                settings=_settings(google_api_key="AQ." + "x" * 20),
                client_override=_ModelNotFoundClient(),
            )
    finally:
        adapter_mod._cached_model_list = original_cache

    # WARNING must name the missing model and at least one alternative.
    warning_lines = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert warning_lines, "Expected at least one WARNING log entry"
    combined = " ".join(warning_lines)
    assert "gemini-99-does-not-exist" in combined, "Warning must name the absent model"
    # Alternatives should include pro/flash models from the fake list.
    assert any(alt in combined for alt in ("gemini-2.5-pro", "gemini-2.5-flash")), (
        f"Expected pro/flash alternatives in warning; got: {combined!r}"
    )


# ---------------------------------------------------------------------------
# Test 5: check_model diagnostic exits non-zero for rejected key, zero for valid one
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_check_model_diagnostic_exit_codes(monkeypatch):
    from backend.scripts.check_model import _main

    # Rejected key (empty) → exit 1.
    monkeypatch.setattr(
        "agents.shared.orchestration.llm_adapter.run_model_check",
        lambda settings=None: _mock_check(key_accepted=False, rejection_reason="empty"),
    )
    exit_code = await _main()
    assert exit_code == 1, f"Expected exit 1 for rejected key, got {exit_code}"

    # Accepted key, model absent → exit 1.
    monkeypatch.setattr(
        "agents.shared.orchestration.llm_adapter.run_model_check",
        lambda settings=None: _mock_check(
            key_accepted=True, model_in_listing=False,
            alternatives=["gemini-2.5-pro", "gemini-2.5-flash"],
        ),
    )
    exit_code2 = await _main()
    assert exit_code2 == 1, f"Expected exit 1 for absent model, got {exit_code2}"

    # Accepted key, model present → exit 0.
    monkeypatch.setattr(
        "agents.shared.orchestration.llm_adapter.run_model_check",
        lambda settings=None: _mock_check(key_accepted=True, model_in_listing=True),
    )
    exit_code3 = await _main()
    assert exit_code3 == 0, f"Expected exit 0 for accepted key + present model, got {exit_code3}"

    # Accepted key, listing unavailable (Azure) → exit 0.
    monkeypatch.setattr(
        "agents.shared.orchestration.llm_adapter.run_model_check",
        lambda settings=None: _mock_check(key_accepted=True, model_in_listing=None),
    )
    exit_code4 = await _main()
    assert exit_code4 == 0, f"Expected exit 0 when listing unavailable, got {exit_code4}"


async def _mock_check(
    *,
    key_accepted: bool,
    rejection_reason: str = "",
    model_in_listing: bool | None = None,
    alternatives: list[str] | None = None,
) -> dict:
    return {
        "provider": "google_adk",
        "model": "gemini-2.5-pro",
        "key_shape": "AQ....23 chars" if key_accepted else "empty",
        "key_accepted": key_accepted,
        "key_rejection_reason": rejection_reason,
        "http_status": 200 if key_accepted else None,
        "model_in_listing": model_in_listing,
        "alternatives": alternatives or [],
    }

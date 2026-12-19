"""Manual weekly canary against a dedicated throwaway account (never run in CI).

Run by hand only:
    TERMINATOR_CANARY_ENABLED=1 \
    TERMINATOR_CANARY_PLATFORM=twitter \
    TERMINATOR_CANARY_STORAGE_STATE_PATH=/path/to/throwaway_storage_state.json \
    TERMINATOR_CANARY_TARGET_URL=https://x.com/<throwaway>/status/<id> \
    TERMINATOR_CANARY_ITEM_ID=<id> \
    pytest tests/canary/test_live_canary.py -v
"""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.playwright_page import create_playwright_page_factory
from backend.integrations.social_media.browser.selectors import PLATFORM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import PlatformSlug, VerificationOutcome
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider


def _canary_skip_reason() -> str | None:
    if os.getenv("CI"):
        return "Live canary must NEVER run in CI."
    if os.getenv("TERMINATOR_CANARY_ENABLED") != "1":
        return "Live canary is skipped by default; set TERMINATOR_CANARY_ENABLED=1 to run by hand."
    return None


@pytest.mark.canary
@pytest.mark.asyncio
async def test_weekly_throwaway_account_delete_and_verify_canary(tmp_path: Path):
    reason = _canary_skip_reason()
    if reason is not None:
        pytest.skip(reason)

    platform_raw = os.environ["TERMINATOR_CANARY_PLATFORM"].strip().lower()
    state_path = Path(os.environ["TERMINATOR_CANARY_STORAGE_STATE_PATH"])
    target_url = os.environ["TERMINATOR_CANARY_TARGET_URL"].strip()
    item_id = os.environ["TERMINATOR_CANARY_ITEM_ID"].strip()

    if not state_path.is_file():
        pytest.fail(f"Canary storage state file not found: {state_path}")

    platform = PlatformSlug(platform_raw)
    storage_state = json.loads(state_path.read_text(encoding="utf-8"))

    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    user_id = uuid4()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state=enc.encrypt(json.dumps(storage_state)),
        session_expires_at=datetime.now(UTC) + timedelta(hours=2),
    )

    session_mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        page_factory=create_playwright_page_factory(headless=True),
        encryptor=enc,
    )
    cred_provider = CredentialProvider(repo=repo, encryptor=enc)
    connector = BrowserSessionConnector(
        selectors=PLATFORM_SELECTORS[platform],
        credential_provider=cred_provider,
        session_manager=session_mgr,
    )

    try:
        attempt = await connector.delete_content(
            user_id=user_id,
            external_item_id=item_id,
            target_url=target_url,
            idempotency_key=f"canary-{uuid4().hex}",
        )
        assert attempt.success is True, f"Canary delete failed (possible selector rot): {attempt}"

        verdict = await connector.verify_item_removal(
            user_id=user_id,
            external_item_id=item_id,
            target_url=target_url,
        )
        assert verdict.outcome == VerificationOutcome.CONFIRMED_REMOVED, (
            f"Canary verify did not confirm removal: {verdict}"
        )
    finally:
        session_mgr.destroy_session(user_id, platform)


def test_canary_guard_skips_by_default_and_blocks_ci(monkeypatch):
    monkeypatch.delenv("TERMINATOR_CANARY_ENABLED", raising=False)
    monkeypatch.delenv("CI", raising=False)
    assert _canary_skip_reason() is not None

    monkeypatch.setenv("TERMINATOR_CANARY_ENABLED", "1")
    monkeypatch.setenv("CI", "true")
    reason = _canary_skip_reason()
    assert reason is not None
    assert "CI" in reason

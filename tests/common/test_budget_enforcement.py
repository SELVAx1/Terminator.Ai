"""Tests for Defect 4: enforce vault cap (no suppress) and consume budget only on successful deletion."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import TWITTER_SELECTORS
from backend.integrations.social_media.browser.session_manager import (
    SessionBudgetExceededError,
    SessionManager,
)
from backend.schemas.domain import PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider, encode_persistent_profile_state


async def _noop_pause(_s: float) -> None:
    return None


def test_vault_daily_cap_is_enforced_without_swallowing_permission_error(tmp_path: Path):
    repo = InMemoryRepository()
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        max_actions_per_session=40,
        daily_cap_per_account=2,
    )
    user_id = uuid4()
    platform = PlatformSlug.TWITTER
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state="enc",
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    # Simulate vault counter already exhausted while daily_action_counters is still 0
    repo.vault_rows[(user_id, platform)]["daily_actions_count"] = 2
    repo.vault_rows[(user_id, platform)]["daily_actions_reset_at"] = datetime.now(UTC) + timedelta(days=1)

    with pytest.raises((SessionBudgetExceededError, PermissionError)):
        mgr.check_and_consume_action_budget(user_id, platform)
    # Daily counter must remain 0 after rollback/rejection
    assert repo.get_daily_action_count(user_id, platform) == 0


@pytest.mark.asyncio
async def test_failed_deletion_does_not_burn_daily_action_budget(tmp_path: Path):
    key = Fernet.generate_key().decode("utf-8")
    enc = TokenEncryptor(key)
    repo = InMemoryRepository()
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        max_actions_per_session=5,
        daily_cap_per_account=5,
    )
    user_id = uuid4()
    platform = PlatformSlug.TWITTER
    pdir = mgr.persistent_profile_path(user_id, platform, create=True)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )

    class _MissingMenuPage:
        def __init__(self) -> None:
            self.url = TWITTER_SELECTORS.home_url
            self.context_cookies = [
                {
                    "name": "auth_token",
                    "value": "tok",
                    "domain": ".x.com",
                    "path": "/",
                    "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
                }
            ]

        async def get_authenticated_handle(self, selector: str = "") -> str | None:
            _ = selector
            return "owner"

        async def get_context_cookies(self) -> list[dict]:
            return list(self.context_cookies)

        async def goto(self, url: str) -> None:
            self.url = url

        async def has_selector(self, selector: str) -> bool:
            return selector == TWITTER_SELECTORS.authenticated_indicator

        async def close(self) -> None:
            return None

    mgr._page_factory = lambda _d: _MissingMenuPage()
    conn = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=enc),
        session_manager=mgr,
        pause_func=_noop_pause,
    )
    res = await conn.delete_content(
        user_id=user_id,
        external_item_id="missing-1",
        source_url="https://x.com/owner/status/1",
    )
    assert res.success is False
    assert repo.get_daily_action_count(user_id, platform) == 0
    assert repo.vault_rows[(user_id, platform)]["daily_actions_count"] == 0

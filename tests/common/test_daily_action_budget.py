"""Tests for Item 13: per-account per-day destructive action budget survives reconnect/re-login."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.session_manager import (
    SessionBudgetExceededError,
    SessionManager,
)
from backend.schemas.domain import PlatformSlug


def test_reconnect_and_expire_do_not_restore_action_budget(tmp_path: Path):
    repo = InMemoryRepository()
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        max_actions_per_session=2,
        daily_cap_per_account=2,
    )
    user_id = uuid4()
    platform = PlatformSlug.INSTAGRAM
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state="enc-1",
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    mgr.mark_active(user_id, platform, expires_at=datetime.now(UTC) + timedelta(days=30))

    # Consume full budget (2 actions)
    mgr.check_and_consume_action_budget(user_id, platform)
    mgr.check_and_consume_action_budget(user_id, platform)
    with pytest.raises(SessionBudgetExceededError):
        mgr.check_and_consume_action_budget(user_id, platform)

    # Expire session & reconnect -> budget must NOT reset
    mgr.expire_session(user_id, platform)
    mgr.mark_active(user_id, platform, expires_at=datetime.now(UTC) + timedelta(days=30))
    with pytest.raises(SessionBudgetExceededError):
        mgr.check_and_consume_action_budget(user_id, platform)


def test_disconnect_and_readd_vault_does_not_restore_action_budget(tmp_path: Path):
    repo = InMemoryRepository()
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        max_actions_per_session=2,
        daily_cap_per_account=2,
    )
    user_id = uuid4()
    platform = PlatformSlug.TWITTER
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state="enc-1",
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    mgr.mark_active(user_id, platform, expires_at=datetime.now(UTC) + timedelta(days=30))

    mgr.check_and_consume_action_budget(user_id, platform)
    mgr.check_and_consume_action_budget(user_id, platform)

    # Full disconnect (deletes vault + destroys session) and re-login
    mgr.destroy_session(user_id, platform)
    repo.delete_vault_login(user_id, platform)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state="enc-2",
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    mgr.mark_active(user_id, platform, expires_at=datetime.now(UTC) + timedelta(days=30))

    with pytest.raises(SessionBudgetExceededError):
        mgr.check_and_consume_action_budget(user_id, platform)


def test_migration_0011_defines_daily_action_counters_table():
    sql = Path("supabase/migrations/0011_daily_action_counters.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.daily_action_counters" in sql
    assert "action_date" in sql
    assert "action_count" in sql

"""Tests for Item 5a: heartbeat-based live_sessions reconcile and row-per-call rate_limit_calls."""

import concurrent.futures
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import PlatformSlug
from backend.security.rate_limiter import PlatformRateLimiter, RateLimitExceededError


class _DummyPage:
    def __init__(self, profile_dir: Path) -> None:
        self._profile_dir = profile_dir

    def close_background(self) -> None:
        return None


def test_reconcile_keeps_fresh_heartbeat_from_other_instance_and_reclaims_stale(tmp_path: Path):
    repo = InMemoryRepository()
    user_live = uuid4()
    user_stale = uuid4()
    now = datetime.now(UTC)

    # Instance A has a genuinely live session with a fresh heartbeat (10s ago)
    repo.upsert_live_session(
        user_id=user_live,
        platform_slug=PlatformSlug.INSTAGRAM,
        instance_id="instance-A",
        profile_dir=str(tmp_path / "live"),
        status="live",
        heartbeat_at=now - timedelta(seconds=10),
    )
    # Instance C crashed and left a stale heartbeat (120s ago > 90s threshold)
    repo.upsert_live_session(
        user_id=user_stale,
        platform_slug=PlatformSlug.TWITTER,
        instance_id="instance-C",
        profile_dir=str(tmp_path / "stale"),
        status="live",
        heartbeat_at=now - timedelta(seconds=120),
    )

    # Instance B starts up and reconciles (must NOT kill instance A!)
    mgr_b = SessionManager(repo=repo, profile_root=tmp_path, page_factory=lambda p: _DummyPage(p))
    mgr_b.reconcile_stale_live_sessions(stale_after_seconds=90, now=now)
    mgr_b.stop_background_tasks()

    rows = {(r["user_id"], r["platform_slug"]): r for r in repo.list_live_sessions()}
    assert rows[(user_live, PlatformSlug.INSTAGRAM)]["status"] == "live"
    assert rows[(user_stale, PlatformSlug.TWITTER)]["status"] == "disconnected"


def test_live_session_heartbeat_updates_and_closes_cleanly(tmp_path: Path):
    repo = InMemoryRepository()
    user_id = uuid4()
    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=lambda p: _DummyPage(p))
    pdir = mgr.persistent_profile_path(user_id, PlatformSlug.TWITTER)

    mgr.open_or_reuse_page(user_id, PlatformSlug.TWITTER, profile_dir=pdir)
    live_rows = [r for r in repo.list_live_sessions() if r["user_id"] == user_id]
    assert len(live_rows) == 1
    assert live_rows[0]["status"] == "live"
    old_hb = live_rows[0]["heartbeat_at"]

    mgr.touch_live_heartbeats(now=old_hb + timedelta(seconds=30))
    updated_rows = [r for r in repo.list_live_sessions() if r["user_id"] == user_id]
    assert updated_rows[0]["heartbeat_at"] > old_hb

    mgr.close_session(user_id, PlatformSlug.TWITTER)
    closed_rows = [r for r in repo.list_live_sessions() if r["user_id"] == user_id]
    assert closed_rows[0]["status"] == "disconnected"
    mgr.stop_background_tasks()


def test_concurrent_rate_limiter_calls_record_exact_count_and_survive_restart():
    repo = InMemoryRepository()
    user_id = str(uuid4())
    limiter_1 = PlatformRateLimiter(default_max_calls=10, window_seconds=900, repo=repo)

    def _hit():
        limiter_1.check_and_consume(user_id, "instagram")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_hit)
        f2 = pool.submit(_hit)
        f1.result()
        f2.result()

    # Fresh limiter instance (simulated restart) MUST see exact count == 2
    assert repo.count_rate_limit_calls(user_id, "instagram", datetime.now(UTC) - timedelta(seconds=900)) == 2
    limiter_2 = PlatformRateLimiter(default_max_calls=2, window_seconds=900, repo=repo)
    with pytest.raises(RateLimitExceededError):
        limiter_2.check_and_consume(user_id, "instagram")


def test_rate_limiter_cooldown_uses_greatest_not_overwrite():
    repo = InMemoryRepository()
    user_id = str(uuid4())
    limiter = PlatformRateLimiter(repo=repo)

    limiter.set_cooldown(user_id, "twitter", retry_after_seconds=3600)
    longer = repo.get_rate_limit_cooldown(user_id, "twitter")
    assert longer is not None

    # A shorter cooldown MUST NOT clobber the longer one
    limiter.set_cooldown(user_id, "twitter", retry_after_seconds=30)
    after = repo.get_rate_limit_cooldown(user_id, "twitter")
    assert after is not None and after >= longer


def test_prune_rate_limit_calls_removes_only_old_rows():
    repo = InMemoryRepository()
    user_id = str(uuid4())
    now = datetime.now(UTC)
    repo.record_rate_limit_call(user_id, "reddit", now - timedelta(days=2))
    repo.record_rate_limit_call(user_id, "reddit", now - timedelta(minutes=5))

    pruned = repo.prune_rate_limit_calls(before=now - timedelta(hours=1))
    assert pruned == 1
    assert repo.count_rate_limit_calls(user_id, "reddit", now - timedelta(days=7)) == 1


def test_migration_0008_uses_row_per_call_and_greatest_cooldown():
    sql = Path("supabase/migrations/0008_durable_live_sessions_and_rates.sql").read_text(
        encoding="utf-8"
    )
    assert "CREATE TABLE IF NOT EXISTS public.live_sessions" in sql
    assert "CREATE TABLE IF NOT EXISTS public.rate_limit_calls" in sql
    assert "CREATE TABLE IF NOT EXISTS public.rate_limit_cooldowns" in sql
    assert "GREATEST(" in sql
    assert "timestamptz[]" not in sql
    assert "service_role" in sql

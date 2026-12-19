"""Tests for Item 5b: durable flow_state restart recovery/reaper and gap-free flow_events SSE replay."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from backend.database.repositories import InMemoryRepository
from backend.schemas.domain import PlatformSlug
from backend.services.connect_session_service import ConnectSessionService
from backend.services.event_bus import CampaignEventBus


@pytest.mark.asyncio
async def test_flow_state_after_restart_marks_row_failed_instead_of_in_progress():
    repo = InMemoryRepository()
    user_id = uuid4()
    flow_id = uuid4()
    now = datetime.now(UTC)

    # Simulate an in-progress flow left behind before a restart
    repo.upsert_flow_state(
        flow_id=flow_id,
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        login_url="https://www.instagram.com/accounts/login/",
        profile_dir="/tmp/p",
        consent_text_version="v1",
        campaign_id=None,
        status="awaiting_login",
        detail="Waiting for sign-in.",
        expires_at=now + timedelta(minutes=5),
    )

    # Fresh service instance after restart (no in-memory page/lock handle)
    svc = ConnectSessionService()
    recovered = svc.recover_or_fail_orphaned_flow(
        user_id=user_id,
        platform=PlatformSlug.INSTAGRAM,
        flow_id=flow_id,
        repo=repo,
    )
    assert recovered is not None
    assert recovered.status == "failed"
    assert "restart" in recovered.detail.lower() or "reconnect" in recovered.detail.lower()

    persisted = repo.get_flow_state(user_id, flow_id)
    assert persisted is not None
    assert persisted["status"] == "failed"
    svc.stop_reaper()


def test_flow_state_reaper_expires_stale_and_deletes_old_terminal():
    repo = InMemoryRepository()
    user_id = uuid4()
    now = datetime.now(UTC)

    stale_id = uuid4()
    repo.upsert_flow_state(
        flow_id=stale_id,
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        login_url="https://x.com/i/flow/login",
        profile_dir="/tmp/stale",
        consent_text_version="v1",
        campaign_id=None,
        status="awaiting_login",
        detail="Waiting",
        expires_at=now - timedelta(minutes=1),
    )
    old_done_id = uuid4()
    repo.upsert_flow_state(
        flow_id=old_done_id,
        user_id=user_id,
        platform_slug=PlatformSlug.REDDIT,
        login_url="https://www.reddit.com/login/",
        profile_dir="/tmp/done",
        consent_text_version="v1",
        campaign_id=None,
        status="completed",
        detail="Done",
        expires_at=now - timedelta(hours=30),
        updated_at=now - timedelta(hours=30),
    )

    svc = ConnectSessionService()
    reaped = svc.reap_flows(repo=repo, now=now, terminal_retention=timedelta(hours=24))
    assert reaped >= 2
    assert repo.get_flow_state(user_id, stale_id)["status"] == "expired"
    assert repo.get_flow_state(user_id, old_done_id) is None
    svc.stop_reaper()


@pytest.mark.asyncio
async def test_event_bus_subscribe_then_replay_has_no_gap_or_duplicates():
    repo = InMemoryRepository()
    bus = CampaignEventBus(repo=repo)
    user_id = uuid4()
    campaign_id = uuid4()

    ev1 = await bus.publish(
        user_id=user_id, campaign_id=campaign_id, event_type="progress_update", data={"n": 1}
    )
    ev2 = await bus.publish(
        user_id=user_id, campaign_id=campaign_id, event_type="progress_update", data={"n": 2}
    )
    assert ev2 > ev1

    # Simulate subscribe-before-replay where ev3 arrives right as replay runs
    queue, replayed, high_water = bus.subscribe_and_replay(
        user_id=user_id, campaign_id=campaign_id, after_id=ev1
    )
    await bus.publish(
        user_id=user_id, campaign_id=campaign_id, event_type="progress_update", data={"n": 3}
    )

    assert [e["data"]["n"] for e in replayed] == [2]
    assert high_water == ev2

    # Drain live queue skipping any id <= high_water
    live_item = await asyncio.wait_for(queue.get(), timeout=1.0)
    assert live_item["id"] > high_water
    assert live_item["data"]["n"] == 3
    bus.unsubscribe(user_id, campaign_id, queue)


@pytest.mark.asyncio
async def test_flow_events_replay_capped_at_500_and_prune_removes_old_rows():
    repo = InMemoryRepository()
    bus = CampaignEventBus(repo=repo)
    user_id = uuid4()
    campaign_id = uuid4()
    old_ts = datetime.now(UTC) - timedelta(days=10)

    # Insert 510 events (first 5 are old)
    for i in range(510):
        repo.append_flow_event(
            user_id=user_id,
            campaign_id=campaign_id,
            event_type="progress_update",
            payload={"i": i},
            created_at=old_ts if i < 5 else datetime.now(UTC),
        )

    replayed = repo.list_flow_events_since(user_id, campaign_id, after_id=0, limit=500)
    assert len(replayed) == 500

    pruned = bus.prune_old_events(older_than=timedelta(days=7))
    assert pruned == 5


def test_migration_0009_defines_flow_state_and_flow_events():
    sql = Path("supabase/migrations/0009_durable_flow_state_and_events.sql").read_text(
        encoding="utf-8"
    )
    assert "CREATE TABLE IF NOT EXISTS public.flow_state" in sql
    assert "CREATE TABLE IF NOT EXISTS public.flow_events" in sql
    assert "auth.uid() = user_id" in sql
    assert "service_role" in sql

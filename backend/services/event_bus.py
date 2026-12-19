"""Server-Sent Events (SSE) pub/sub bus backed by monotonic flow_events cursor storage."""

import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

MAX_SSE_REPLAY_EVENTS = 500


class CampaignEventBus:
    """Broadcasts typed conversation/progress events with gap-free, bounded cursor replay."""

    def __init__(self, repo: Any | None = None) -> None:
        self._repo = repo
        self._subscribers: dict[tuple[UUID, UUID], set[asyncio.Queue[dict[str, Any]]]] = defaultdict(
            set
        )
        self._next_local_id = 1

    def subscribe(self, user_id: UUID, campaign_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[(user_id, campaign_id)].add(q)
        return q

    def subscribe_and_replay(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        after_id: int = 0,
        limit: int = MAX_SSE_REPLAY_EVENTS,
    ) -> tuple[asyncio.Queue[dict[str, Any]], list[dict[str, Any]], int]:
        """Subscribe FIRST, then replay up to `limit` persisted events after `after_id`.

        Returns (queue, replayed_events, high_water_id). Callers skip any live queue event
        with id <= high_water_id so events published during replay never duplicate or drop.
        """
        queue = self.subscribe(user_id, campaign_id)
        replayed: list[dict[str, Any]] = []
        high_water = after_id
        if self._repo is not None and hasattr(self._repo, "list_flow_events_since"):
            rows = self._repo.list_flow_events_since(
                user_id,
                campaign_id,
                after_id=after_id,
                limit=min(max(1, limit), MAX_SSE_REPLAY_EVENTS),
            )
            for row in rows:
                eid = int(row["id"])
                high_water = max(high_water, eid)
                replayed.append(
                    {
                        "id": eid,
                        "event": str(row["event_type"]),
                        "data": dict(row.get("payload") or {}),
                    }
                )
        return queue, replayed, high_water

    def unsubscribe(
        self, user_id: UUID, campaign_id: UUID, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        subs = self._subscribers.get((user_id, campaign_id))
        if subs:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop((user_id, campaign_id), None)

    def prune_old_events(self, *, older_than: timedelta = timedelta(days=7)) -> int:
        if self._repo is None or not hasattr(self._repo, "prune_flow_events"):
            return 0
        cutoff = datetime.now(UTC) - older_than
        return int(self._repo.prune_flow_events(before=cutoff))

    async def publish(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        event_type: str,
        data: dict[str, Any],
    ) -> int:
        if self._repo is not None and hasattr(self._repo, "append_flow_event"):
            event_id = int(
                self._repo.append_flow_event(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    event_type=event_type,
                    payload=data,
                )
            )
        else:
            event_id = self._next_local_id
            self._next_local_id += 1

        frame = {"id": event_id, "event": event_type, "data": data}
        for q in list(self._subscribers.get((user_id, campaign_id), ())):
            await q.put(frame)
        return event_id

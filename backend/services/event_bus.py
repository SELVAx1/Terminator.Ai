"""In-process per-campaign Server-Sent Events (SSE) pub/sub bus."""

import asyncio
from collections import defaultdict
from typing import Any
from uuid import UUID


class CampaignEventBus:
    """Broadcasts typed conversation/progress events to active SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: dict[tuple[UUID, UUID], set[asyncio.Queue[dict[str, Any]]]] = defaultdict(
            set
        )

    def subscribe(self, user_id: UUID, campaign_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[(user_id, campaign_id)].add(q)
        return q

    def unsubscribe(
        self, user_id: UUID, campaign_id: UUID, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        subs = self._subscribers.get((user_id, campaign_id))
        if subs:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop((user_id, campaign_id), None)

    async def publish(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        for q in list(self._subscribers.get((user_id, campaign_id), ())):
            await q.put({"event": event_type, "data": data})

"""Asynchronous discovery worker handling paginated sweeps and rate-limit backoffs."""

from datetime import datetime
from uuid import UUID

import httpx

from backend.schemas.domain import PlatformSlug
from backend.security.rate_limiter import RateLimitExceededError
from backend.tools.gateway import ToolGateway
from workers.queue import BackgroundJob, InMemoryJobQueue, JobStatus, compute_backoff_seconds


class DiscoveryWorker:
    """Processes queued discovery jobs cleanly with rate-limit rescheduling."""

    JOB_TYPE = "discovery_sweep"

    def __init__(self, *, gateway: ToolGateway, queue: InMemoryJobQueue) -> None:
        self._gateway = gateway
        self._queue = queue

    def enqueue_discovery(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        platform_slug: PlatformSlug,
        usernames: list[str] | None = None,
        profile_urls: list[str] | None = None,
    ) -> BackgroundJob:
        return self._queue.enqueue(
            BackgroundJob(
                job_type=self.JOB_TYPE,
                user_id=user_id,
                campaign_id=campaign_id,
                payload={
                    "platform": platform_slug.value,
                    "usernames": usernames or [],
                    "profile_urls": profile_urls or [],
                },
            )
        )

    async def process_due_jobs(self, now: datetime | None = None) -> list[BackgroundJob]:
        processed: list[BackgroundJob] = []
        for job in self._queue.list_due(self.JOB_TYPE, now=now):
            job.attempts += 1
            job.status = JobStatus.RUNNING
            try:
                await self._gateway.discover_platform_footprints(
                    user_id=job.user_id,
                    campaign_id=job.campaign_id,
                    platform_slug=PlatformSlug(job.payload["platform"]),
                    usernames=job.payload.get("usernames"),
                    profile_urls=job.payload.get("profile_urls"),
                )
                job.status = JobStatus.COMPLETED
            except RateLimitExceededError as exc:
                self._queue.reschedule(
                    job.id, delay_seconds=exc.retry_after_seconds, error=str(exc), now=now
                )
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                delay = compute_backoff_seconds(job.attempts)
                self._queue.reschedule(job.id, delay_seconds=delay, error=str(exc), now=now)
            processed.append(job)
        return processed

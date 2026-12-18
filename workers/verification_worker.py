"""Scheduled verification worker running follow-up removal checks."""

from datetime import datetime
from uuid import UUID

from backend.schemas.domain import PlatformSlug, VerificationOutcome
from backend.tools.gateway import ToolGateway
from workers.queue import BackgroundJob, InMemoryJobQueue, JobStatus

FOLLOWUP_DELAYS_SECONDS = (3600, 86400, 604800)  # +1h, +24h, +7d


class VerificationWorker:
    """Executes delayed and follow-up verification checks via ToolGateway."""

    JOB_TYPE = "verify_removal"

    def __init__(self, *, gateway: ToolGateway, queue: InMemoryJobQueue) -> None:
        self._gateway = gateway
        self._queue = queue

    def schedule_verification(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID,
        platform_slug: PlatformSlug,
        deletion_request_id: UUID | None = None,
        run_after: datetime | None = None,
    ) -> BackgroundJob:
        kwargs = {"run_after": run_after} if run_after else {}
        return self._queue.enqueue(
            BackgroundJob(
                job_type=self.JOB_TYPE,
                user_id=user_id,
                campaign_id=campaign_id,
                payload={
                    "footprint_id": str(footprint_id),
                    "platform": platform_slug.value,
                    "deletion_request_id": str(deletion_request_id) if deletion_request_id else None,
                },
                max_attempts=len(FOLLOWUP_DELAYS_SECONDS) + 1,
                **kwargs,
            )
        )

    async def process_due_jobs(self, now: datetime | None = None) -> list[BackgroundJob]:
        processed: list[BackgroundJob] = []
        for job in self._queue.list_due(self.JOB_TYPE, now=now):
            job.attempts += 1
            job.status = JobStatus.RUNNING
            req_id = (
                UUID(job.payload["deletion_request_id"])
                if job.payload.get("deletion_request_id")
                else None
            )
            res = await self._gateway.verify_footprint_removal(
                user_id=job.user_id,
                campaign_id=job.campaign_id,
                footprint_id=UUID(job.payload["footprint_id"]),
                platform_slug=PlatformSlug(job.payload["platform"]),
                deletion_request_id=req_id,
            )
            if res.outcome in (VerificationOutcome.PROCESSING, VerificationOutcome.INCONCLUSIVE):
                idx = min(job.attempts - 1, len(FOLLOWUP_DELAYS_SECONDS) - 1)
                self._queue.reschedule(
                    job.id,
                    delay_seconds=FOLLOWUP_DELAYS_SECONDS[idx],
                    error=f"Verification outcome={res.outcome.value}; follow-up scheduled.",
                    now=now,
                )
            else:
                job.status = JobStatus.COMPLETED
            processed.append(job)
        return processed

"""Shared durable job queue primitives and bounded backoff helpers."""

import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class BackgroundJob:
    job_type: str
    user_id: UUID
    campaign_id: UUID
    payload: dict[str, Any] = field(default_factory=dict)
    id: UUID = field(default_factory=uuid4)
    status: JobStatus = JobStatus.QUEUED
    attempts: int = 0
    max_attempts: int = 4
    run_after: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_error: str | None = None


def compute_backoff_seconds(
    attempt: int,
    *,
    base_seconds: int = 5,
    max_seconds: int = 3600,
    jitter: bool = False,
) -> int:
    """Compute bounded exponential backoff delay."""
    delay = min(max_seconds, base_seconds * (2 ** max(0, attempt - 1)))
    if jitter:
        delay += random.randint(0, max(1, delay // 4))
    return int(delay)


class InMemoryJobQueue:
    """Durable-semantics job queue for async worker testing and local execution."""

    def __init__(self) -> None:
        self._jobs: dict[UUID, BackgroundJob] = {}

    def enqueue(self, job: BackgroundJob) -> BackgroundJob:
        self._jobs[job.id] = job
        return job

    def list_due(self, job_type: str, now: datetime | None = None) -> list[BackgroundJob]:
        ref = now or datetime.now(UTC)
        return [
            j
            for j in self._jobs.values()
            if j.job_type == job_type
            and j.status in (JobStatus.QUEUED, JobStatus.RETRYING)
            and j.run_after <= ref
        ]

    def reschedule(
        self,
        job_id: UUID,
        *,
        delay_seconds: int,
        error: str,
        now: datetime | None = None,
    ) -> BackgroundJob:
        job = self._jobs[job_id]
        ref = now or datetime.now(UTC)
        if job.attempts >= job.max_attempts:
            job.status = JobStatus.FAILED
            job.last_error = error
        else:
            job.status = JobStatus.RETRYING
            job.run_after = ref + timedelta(seconds=max(1, delay_seconds))
            job.last_error = error
        return job

"""Background worker monitoring async deletion requests and handling bounded retries."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import DeletionRequestRead, LifecycleStatus
from workers.queue import compute_backoff_seconds


class RequestMonitorWorker:
    """Monitors pending deletion requests.

    Destructive mutations are strictly single-shot (zero retries). Bounded retries
    are allowed only for idempotent read-only status polling.
    """

    def __init__(
        self,
        *,
        repo: TerminatorRepository,
        max_retries: int = 0,
        status_poll_max_retries: int = 3,
    ) -> None:
        self._repo = repo
        self._max_retries = max_retries
        self._status_poll_max_retries = status_poll_max_retries

    def advance_request_status(
        self,
        *,
        user_id: UUID,
        request_id: UUID,
        campaign_id: UUID,
        new_status: LifecycleStatus,
        note: str = "",
    ) -> DeletionRequestRead | None:
        reqs = self._repo.list_deletion_requests(user_id, campaign_id)
        target = next((r for r in reqs if r.id == request_id), None)
        if target is None:
            return None

        prev = target.status
        updated = self._repo.update_deletion_request(
            user_id,
            request_id,
            {"status": new_status, "last_error_message": note or None},
        )
        self._repo.add_request_event(
            user_id=user_id,
            deletion_request_id=request_id,
            from_status=prev.value,
            to_status=new_status.value,
            actor_type="worker",
            event_payload={"note": note},
        )
        return updated

    def record_mutation_failure(
        self,
        *,
        user_id: UUID,
        request_id: UUID,
        campaign_id: UUID,
        error_code: str,
        error_message: str,
    ) -> DeletionRequestRead | None:
        """Record a destructive mutation failure once and skip permanently (zero retries)."""
        reqs = self._repo.list_deletion_requests(user_id, campaign_id)
        target = next((r for r in reqs if r.id == request_id), None)
        if target is None:
            return None

        updated = self._repo.update_deletion_request(
            user_id,
            request_id,
            {
                "status": LifecycleStatus.FAILED,
                "retry_count": target.retry_count,
                "next_retry_at": None,
                "last_error_code": error_code,
                "last_error_message": error_message,
            },
        )
        self._repo.add_request_event(
            user_id=user_id,
            deletion_request_id=request_id,
            from_status=target.status.value,
            to_status=LifecycleStatus.FAILED.value,
            actor_type="worker",
            event_payload={
                "error_code": error_code,
                "retried": False,
                "action": "recorded_once_and_skipped",
            },
        )
        return updated

    def record_status_poll_retry(
        self,
        *,
        user_id: UUID,
        request_id: UUID,
        campaign_id: UUID,
        error_code: str,
        error_message: str,
        now: datetime | None = None,
    ) -> DeletionRequestRead | None:
        """Schedule bounded retries strictly for idempotent read-only status polling."""
        reqs = self._repo.list_deletion_requests(user_id, campaign_id)
        target = next((r for r in reqs if r.id == request_id), None)
        if target is None:
            return None

        next_count = target.retry_count + 1
        ref = now or datetime.now(UTC)
        if next_count > self._status_poll_max_retries:
            new_status = LifecycleStatus.INCONCLUSIVE
            next_retry = None
        else:
            new_status = LifecycleStatus.IN_PROGRESS
            next_retry = ref + timedelta(seconds=compute_backoff_seconds(next_count))

        updated = self._repo.update_deletion_request(
            user_id,
            request_id,
            {
                "status": new_status,
                "retry_count": next_count,
                "next_retry_at": next_retry,
                "last_error_code": error_code,
                "last_error_message": error_message,
            },
        )
        self._repo.add_request_event(
            user_id=user_id,
            deletion_request_id=request_id,
            from_status=target.status.value,
            to_status=new_status.value,
            actor_type="worker",
            event_payload={
                "retry_count": next_count,
                "error_code": error_code,
                "operation": "status_poll",
            },
        )
        return updated

    def record_transient_failure(
        self,
        *,
        user_id: UUID,
        request_id: UUID,
        campaign_id: UUID,
        error_code: str,
        error_message: str,
        now: datetime | None = None,
    ) -> DeletionRequestRead | None:
        """Respect max_retries (0 by default -> single-shot failure for destructive work)."""
        reqs = self._repo.list_deletion_requests(user_id, campaign_id)
        target = next((r for r in reqs if r.id == request_id), None)
        if target is None:
            return None

        if self._max_retries <= 0:
            return self.record_mutation_failure(
                user_id=user_id,
                request_id=request_id,
                campaign_id=campaign_id,
                error_code=error_code,
                error_message=error_message,
            )

        next_count = target.retry_count + 1
        ref = now or datetime.now(UTC)
        if next_count > self._max_retries:
            new_status = LifecycleStatus.FAILED
            next_retry = None
        else:
            new_status = LifecycleStatus.IN_PROGRESS
            next_retry = ref + timedelta(seconds=compute_backoff_seconds(next_count))

        updated = self._repo.update_deletion_request(
            user_id,
            request_id,
            {
                "status": new_status,
                "retry_count": next_count,
                "next_retry_at": next_retry,
                "last_error_code": error_code,
                "last_error_message": error_message,
            },
        )
        self._repo.add_request_event(
            user_id=user_id,
            deletion_request_id=request_id,
            from_status=target.status.value,
            to_status=new_status.value,
            actor_type="worker",
            event_payload={"retry_count": next_count, "error_code": error_code},
        )
        return updated

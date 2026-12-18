"""Shared audit logging helper."""

from typing import Any
from uuid import UUID

from backend.database.repositories import TerminatorRepository


class AuditService:
    """Writes immutable audit records for security-relevant events."""

    def __init__(self, repo: TerminatorRepository) -> None:
        self._repo = repo

    def log_user_action(
        self,
        *,
        user_id: UUID,
        action: str,
        resource_type: str,
        resource_id: UUID | None = None,
        decision: str = "executed",
        reason: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._repo.record_audit_log(
            user_id=user_id,
            actor_type="user",
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            decision=decision,
            reason=reason,
            metadata=metadata,
        )

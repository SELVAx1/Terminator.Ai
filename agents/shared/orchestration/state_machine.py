"""Shared campaign & request lifecycle state machine (with PARTIALLY_COMPLETED & BLOCKED_BY_PLATFORM)."""

from backend.schemas.domain import LifecycleStatus

ALLOWED_TRANSITIONS: dict[LifecycleStatus, set[LifecycleStatus]] = {
    LifecycleStatus.DISCOVERED: {
        LifecycleStatus.CLASSIFIED,
        LifecycleStatus.FAILED,
        LifecycleStatus.CANCELLED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.BLOCKED_BY_PLATFORM,
    },
    LifecycleStatus.CLASSIFIED: {
        LifecycleStatus.PLANNED,
        LifecycleStatus.EXEMPTED,
        LifecycleStatus.FAILED,
        LifecycleStatus.CANCELLED,
        LifecycleStatus.NEEDS_USER_ACTION,
    },
    LifecycleStatus.PLANNED: {
        LifecycleStatus.AUTHORIZED,
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.BLOCKED_BY_PLATFORM,
        LifecycleStatus.EXEMPTED,
        LifecycleStatus.CANCELLED,
        LifecycleStatus.FAILED,
    },
    LifecycleStatus.AUTHORIZED: {
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.SUBMITTED,
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.BLOCKED_BY_PLATFORM,
        LifecycleStatus.FAILED,
        LifecycleStatus.CANCELLED,
    },
    LifecycleStatus.SUBMITTED: {
        LifecycleStatus.ACKNOWLEDGED,
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.VERIFIED,
        LifecycleStatus.REJECTED,
        LifecycleStatus.INCONCLUSIVE,
        LifecycleStatus.FAILED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.BLOCKED_BY_PLATFORM,
    },
    LifecycleStatus.ACKNOWLEDGED: {
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.VERIFIED,
        LifecycleStatus.REJECTED,
        LifecycleStatus.INCONCLUSIVE,
        LifecycleStatus.FAILED,
        LifecycleStatus.NEEDS_USER_ACTION,
    },
    LifecycleStatus.IN_PROGRESS: {
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.VERIFIED,
        LifecycleStatus.REJECTED,
        LifecycleStatus.INCONCLUSIVE,
        LifecycleStatus.FAILED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.BLOCKED_BY_PLATFORM,
    },
    LifecycleStatus.PARTIALLY_COMPLETED: {
        LifecycleStatus.AUTHORIZED,
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.VERIFIED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.BLOCKED_BY_PLATFORM,
        LifecycleStatus.FAILED,
        LifecycleStatus.CANCELLED,
    },
    LifecycleStatus.NEEDS_USER_ACTION: {
        LifecycleStatus.AUTHORIZED,
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.SUBMITTED,
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.VERIFIED,
        LifecycleStatus.CANCELLED,
        LifecycleStatus.EXEMPTED,
        LifecycleStatus.BLOCKED_BY_PLATFORM,
    },
    LifecycleStatus.BLOCKED_BY_PLATFORM: {
        LifecycleStatus.AUTHORIZED,
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.CANCELLED,
    },
    LifecycleStatus.INCONCLUSIVE: {
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.VERIFIED,
        LifecycleStatus.REJECTED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.FAILED,
    },
    LifecycleStatus.VERIFIED: set(),
    LifecycleStatus.REJECTED: set(),
    LifecycleStatus.FAILED: {LifecycleStatus.AUTHORIZED, LifecycleStatus.CANCELLED},
    LifecycleStatus.EXEMPTED: set(),
    LifecycleStatus.CANCELLED: set(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when an invalid lifecycle transition is attempted."""


def assert_valid_transition(current: LifecycleStatus, target: LifecycleStatus) -> LifecycleStatus:
    """Validate and return target status, or raise InvalidStateTransitionError."""
    if current == target:
        return target
    allowed = ALLOWED_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise InvalidStateTransitionError(
            f"Invalid lifecycle transition from {current.value} to {target.value}."
        )
    return target

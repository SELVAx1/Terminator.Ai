"""Unit tests for the lifecycle state machine including PARTIALLY_COMPLETED and BLOCKED_BY_PLATFORM."""

import pytest

from agents.shared.orchestration.state_machine import (
    InvalidStateTransitionError,
    assert_valid_transition,
)
from backend.schemas.domain import LifecycleStatus


def test_valid_lifecycle_progression():
    status = LifecycleStatus.DISCOVERED
    for nxt in (
        LifecycleStatus.CLASSIFIED,
        LifecycleStatus.PLANNED,
        LifecycleStatus.AUTHORIZED,
        LifecycleStatus.IN_PROGRESS,
        LifecycleStatus.PARTIALLY_COMPLETED,
        LifecycleStatus.NEEDS_USER_ACTION,
        LifecycleStatus.VERIFIED,
    ):
        status = assert_valid_transition(status, nxt)
    assert status == LifecycleStatus.VERIFIED


def test_blocked_by_platform_and_invalid_skip():
    assert (
        assert_valid_transition(
            LifecycleStatus.IN_PROGRESS, LifecycleStatus.BLOCKED_BY_PLATFORM
        )
        == LifecycleStatus.BLOCKED_BY_PLATFORM
    )
    with pytest.raises(InvalidStateTransitionError):
        assert_valid_transition(LifecycleStatus.DISCOVERED, LifecycleStatus.VERIFIED)

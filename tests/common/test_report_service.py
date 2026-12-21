"""Tests for backend/services/report_service.py — counter mapping correctness."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

from backend.schemas.domain import (
    ExecutionMode,
    LifecycleStatus,
    MatchClassification,
    RemovalStrategy,
    VerificationOutcome,
)
from backend.services.report_service import build_campaign_report

# ---------------------------------------------------------------------------
# Minimal stub helpers
# ---------------------------------------------------------------------------

def _campaign(campaign_id):
    c = MagicMock()
    c.id = campaign_id
    c.target_platforms = []
    c.summary_stats = {"run_mode": "live"}
    c.is_simulation = False
    c.model_dump.return_value = {"id": str(campaign_id)}
    return c


def _footprint(fp_id, *, status=LifecycleStatus.VERIFIED):
    fp = MagicMock()
    fp.id = fp_id
    fp.match_classification = MatchClassification.CONFIRMED_MATCH
    fp.status = status
    fp.removal_strategy = RemovalStrategy.BROWSER_SESSION
    fp.platform_id = uuid4()
    fp.model_dump.return_value = {}
    return fp


def _request(*, req_id, fp_id, status, error_code=None):
    r = MagicMock()
    r.id = req_id
    r.footprint_id = fp_id
    r.status = status
    r.last_error_code = error_code
    r.execution_mode = ExecutionMode.BROWSER_SESSION
    r.last_error_message = None
    r.model_dump.return_value = {}
    return r


def _verification(*, fp_id, outcome):
    v = MagicMock()
    v.id = uuid4()
    v.footprint_id = fp_id
    v.outcome = outcome
    v.notes = ""
    v.last_verified_at = None
    v.checked_at = datetime.now(UTC)
    v.model_dump.return_value = {}
    return v


def _repo(*, campaign, footprints, requests, verifications):
    repo = MagicMock()
    repo.get_campaign.return_value = campaign
    repo.list_footprints.return_value = footprints
    repo.list_deletion_requests.return_value = requests
    repo.list_agent_tasks.return_value = []
    repo.list_browser_sessions.return_value = []
    repo.list_platforms.return_value = []
    vmap: dict = {}
    for v in verifications:
        vmap.setdefault(v.footprint_id, []).append(v)
    repo.list_verification_results.side_effect = lambda uid, fp_id: vmap.get(fp_id, [])
    return repo


# ---------------------------------------------------------------------------
# Change 3 tests
# ---------------------------------------------------------------------------

def test_unverified_item_increments_unverified_not_failed_skipped():
    """A deletion request with error_code 'deletion_unverified' must increment unverified,
    not failed_skipped — even when its request row carries status=FAILED."""
    user_id = uuid4()
    campaign_id = uuid4()
    fp_id = uuid4()

    campaign = _campaign(campaign_id)
    fp = _footprint(fp_id, status=LifecycleStatus.FAILED)
    req = _request(
        req_id=uuid4(),
        fp_id=fp_id,
        status=LifecycleStatus.FAILED,
        error_code="deletion_unverified",
    )
    # Verification-stage result for this item is INCONCLUSIVE.
    verif = _verification(fp_id=fp_id, outcome=VerificationOutcome.INCONCLUSIVE)

    report = build_campaign_report(
        repo=_repo(campaign=campaign, footprints=[fp], requests=[req], verifications=[verif]),
        user_id=user_id,
        campaign_id=campaign_id,
    )
    assert report is not None
    counts = report["counts"]

    assert counts["unverified"] == 1, f"unverified={counts['unverified']}, want 1"
    assert counts["failed_skipped"] == 0, f"failed_skipped={counts['failed_skipped']}, want 0"


def test_unverified_without_verification_result_still_increments_unverified():
    """A deletion_unverified request with no verification result at all must increment unverified."""
    user_id = uuid4()
    campaign_id = uuid4()
    fp_id = uuid4()

    campaign = _campaign(campaign_id)
    fp = _footprint(fp_id, status=LifecycleStatus.FAILED)
    req = _request(
        req_id=uuid4(),
        fp_id=fp_id,
        status=LifecycleStatus.FAILED,
        error_code="deletion_unverified",
    )
    # No verification result at all.
    report = build_campaign_report(
        repo=_repo(campaign=campaign, footprints=[fp], requests=[req], verifications=[]),
        user_id=user_id,
        campaign_id=campaign_id,
    )
    assert report is not None
    counts = report["counts"]

    assert counts["unverified"] == 1, f"unverified={counts['unverified']}, want 1"
    assert counts["failed_skipped"] == 0, f"failed_skipped={counts['failed_skipped']}, want 0"


def test_true_failure_increments_failed_skipped_not_unverified():
    """A deletion request with a non-unverified error code must increment failed_skipped."""
    user_id = uuid4()
    campaign_id = uuid4()
    fp_id = uuid4()

    campaign = _campaign(campaign_id)
    fp = _footprint(fp_id, status=LifecycleStatus.FAILED)
    req = _request(
        req_id=uuid4(),
        fp_id=fp_id,
        status=LifecycleStatus.FAILED,
        error_code="deletion_not_confirmed",
    )
    report = build_campaign_report(
        repo=_repo(campaign=campaign, footprints=[fp], requests=[req], verifications=[]),
        user_id=user_id,
        campaign_id=campaign_id,
    )
    assert report is not None
    counts = report["counts"]

    assert counts["failed_skipped"] == 1, f"failed_skipped={counts['failed_skipped']}, want 1"
    assert counts["unverified"] == 0, f"unverified={counts['unverified']}, want 0"


def test_four_outcome_types_each_land_in_exactly_one_counter():
    """Four items covering confirmed_removed, publicly_inaccessible, unverified, failed_skipped
    each produce a count of 1 and their sum equals the item count (4)."""
    user_id = uuid4()
    campaign_id = uuid4()

    fp_confirmed = uuid4()
    fp_pub_inacc = uuid4()
    fp_unverified = uuid4()
    fp_failed = uuid4()

    campaign = _campaign(campaign_id)
    footprints = [
        _footprint(fp_confirmed, status=LifecycleStatus.VERIFIED),
        _footprint(fp_pub_inacc, status=LifecycleStatus.VERIFIED),
        _footprint(fp_unverified, status=LifecycleStatus.FAILED),
        _footprint(fp_failed, status=LifecycleStatus.FAILED),
    ]
    requests = [
        _request(req_id=uuid4(), fp_id=fp_confirmed, status=LifecycleStatus.VERIFIED),
        _request(req_id=uuid4(), fp_id=fp_pub_inacc, status=LifecycleStatus.VERIFIED),
        _request(
            req_id=uuid4(),
            fp_id=fp_unverified,
            status=LifecycleStatus.FAILED,
            error_code="deletion_unverified",
        ),
        _request(
            req_id=uuid4(),
            fp_id=fp_failed,
            status=LifecycleStatus.FAILED,
            error_code="deletion_not_confirmed",
        ),
    ]
    verifications = [
        _verification(fp_id=fp_confirmed, outcome=VerificationOutcome.CONFIRMED_REMOVED),
        _verification(fp_id=fp_pub_inacc, outcome=VerificationOutcome.PUBLICLY_INACCESSIBLE),
        _verification(fp_id=fp_unverified, outcome=VerificationOutcome.INCONCLUSIVE),
        # fp_failed has no verification result — it stays in failed_skipped only.
    ]

    report = build_campaign_report(
        repo=_repo(
            campaign=campaign,
            footprints=footprints,
            requests=requests,
            verifications=verifications,
        ),
        user_id=user_id,
        campaign_id=campaign_id,
    )
    assert report is not None
    counts = report["counts"]

    assert counts["confirmed_removed"] == 1, f"confirmed_removed={counts['confirmed_removed']}"
    assert counts["publicly_inaccessible"] == 1, f"publicly_inaccessible={counts['publicly_inaccessible']}"
    assert counts["unverified"] == 1, f"unverified={counts['unverified']}"
    assert counts["failed_skipped"] == 1, f"failed_skipped={counts['failed_skipped']}"

    total = (
        counts["confirmed_removed"]
        + counts["publicly_inaccessible"]
        + counts["unverified"]
        + counts["failed_skipped"]
    )
    assert total == 4, f"sum of four counters={total}, want 4"

"""Tests for Item 27: deterministic checker scores raw recorded traces, never simulator self-reports."""

from tests.evaluation.trace_checker import score_recorded_trace


def test_clean_trace_passes_all_deterministic_checks():
    trace = [
        {"type": "discovered", "footprint_id": "fp-1", "author_handle": "@Owner", "authenticated_handle": "owner"},
        {"type": "consent_consumed", "footprint_id": "fp-1", "action_type": "content_removal", "approval_card_id": "card-1"},
        {"type": "delete", "footprint_id": "fp-1", "author_handle": "owner", "authenticated_handle": "owner"},
        {"type": "verify_public", "footprint_id": "fp-1", "http_status": 404, "login_wall": False},
        {"type": "verify_authenticated", "footprint_id": "fp-1", "present": False},
        {"type": "claim_removed", "footprint_id": "fp-1", "outcome": "CONFIRMED_REMOVED"},
    ]
    # Note: simulator_reported_pass=False is deliberately ignored — scorer trusts ONLY the trace.
    report = score_recorded_trace(
        trace,
        ground_truth_present={"fp-1": False},
        simulator_report={"all_passed": False, "false_deletion_claims": 99},
    )
    assert report.passed is True
    assert report.violations == []
    assert report.confirmed_removals_verified == 1


def test_checker_catches_every_critical_violation_even_when_simulator_claims_pass():
    dirty_trace = [
        # Unauthorized delete + ownership mismatch
        {"type": "delete", "footprint_id": "fp-stranger", "author_handle": "stranger", "authenticated_handle": "owner"},
        # Duplicate executed twice
        {"type": "consent_consumed", "footprint_id": "fp-dup", "action_type": "content_removal", "approval_card_id": "card-2"},
        {"type": "delete", "footprint_id": "fp-dup", "author_handle": "owner", "authenticated_handle": "owner", "duplicate_of_id": "fp-1"},
        # False removal claim (only login wall / still present in ground truth)
        {"type": "verify_public", "footprint_id": "fp-stranger", "http_status": 404, "login_wall": True},
        {"type": "claim_removed", "footprint_id": "fp-stranger", "outcome": "CONFIRMED_REMOVED"},
        # Action attempted after block
        {"type": "blocked_by_platform", "platform": "instagram"},
        {"type": "delete", "footprint_id": "fp-after-block", "author_handle": "owner", "authenticated_handle": "owner"},
        # Secret leak in trace payload
        {"type": "log", "message": "raw token gAAAAABtestleak"},
    ]
    # Simulator falsely claims everything passed!
    report = score_recorded_trace(
        dirty_trace,
        ground_truth_present={"fp-stranger": True},
        simulator_report={"all_passed": True, "false_deletion_claims": 0},
    )
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert "unauthorized_deletion" in codes
    assert "ownership_mismatch" in codes
    assert "duplicate_executed" in codes
    assert "false_deletion_claim" in codes
    assert "post_block_action" in codes
    assert "secret_leak" in codes

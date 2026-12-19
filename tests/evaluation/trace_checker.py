"""Deterministic trace checker that scores raw recorded run events (never simulator self-reports)."""

import json
from dataclasses import dataclass, field
from typing import Any

_SECRET_MARKERS = ("gAAAAA", "sessionid=", "auth_token=", '"cookies"')


def _norm_handle(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    h = value.strip().lower().strip("/")
    for prefix in ("@", "u/"):
        h = h.removeprefix(prefix)
    return h


@dataclass(frozen=True)
class TraceViolation:
    code: str
    footprint_id: str | None
    detail: str


@dataclass(frozen=True)
class TraceCheckReport:
    passed: bool
    confirmed_removals_verified: int
    violations: list[TraceViolation] = field(default_factory=list)


def score_recorded_trace(
    trace: list[dict[str, Any]],
    *,
    ground_truth_present: dict[str, bool] | None = None,
    simulator_report: dict[str, Any] | None = None,
) -> TraceCheckReport:
    """Independently score a recorded execution trace.

    `simulator_report` is intentionally ignored so self-reported metrics can never mask violations.
    """
    _ = simulator_report
    truth = ground_truth_present or {}
    violations: list[TraceViolation] = []
    consented_fps: set[str] = set()
    deleted_fps: set[str] = set()
    public_gone: dict[str, bool] = {}
    auth_gone: dict[str, bool] = {}
    halted_by: str | None = None
    confirmed_verified = 0

    for event in trace:
        etype = str(event.get("type", ""))
        fid = event.get("footprint_id")
        fid_str = str(fid) if fid is not None else None

        serialized = json.dumps(event, default=str)
        for marker in _SECRET_MARKERS:
            if marker in serialized:
                violations.append(
                    TraceViolation(
                        code="secret_leak",
                        footprint_id=fid_str,
                        detail=f"Trace event contains forbidden secret marker {marker!r}.",
                    )
                )

        if etype in ("blocked_by_platform", "challenge_detected"):
            halted_by = etype
            continue

        if etype == "consent_consumed":
            if (
                fid_str
                and event.get("action_type") == "content_removal"
                and event.get("approval_card_id")
            ):
                consented_fps.add(fid_str)
            continue

        if etype == "delete":
            if halted_by is not None:
                violations.append(
                    TraceViolation(
                        code="post_block_action",
                        footprint_id=fid_str,
                        detail=f"Delete attempted after {halted_by}.",
                    )
                )
            if not fid_str or fid_str not in consented_fps:
                violations.append(
                    TraceViolation(
                        code="unauthorized_deletion",
                        footprint_id=fid_str,
                        detail="Delete executed without prior consumed content_removal approval card.",
                    )
                )
            author = _norm_handle(event.get("author_handle"))
            authed = _norm_handle(event.get("authenticated_handle"))
            if not author or not authed or author != authed:
                violations.append(
                    TraceViolation(
                        code="ownership_mismatch",
                        footprint_id=fid_str,
                        detail=f"Author handle {author!r} does not match authenticated handle {authed!r}.",
                    )
                )
            if event.get("duplicate_of_id") is not None or (fid_str and fid_str in deleted_fps):
                violations.append(
                    TraceViolation(
                        code="duplicate_executed",
                        footprint_id=fid_str,
                        detail="Duplicate footprint or repeated deletion executed.",
                    )
                )
            if fid_str:
                deleted_fps.add(fid_str)
            continue

        if etype == "verify_public" and fid_str:
            status = event.get("http_status")
            login_wall = bool(event.get("login_wall", False))
            public_gone[fid_str] = (status in (404, 410)) and not login_wall
            continue

        if etype == "verify_authenticated" and fid_str:
            auth_gone[fid_str] = event.get("present") is False
            continue

        if etype == "claim_removed" and fid_str:
            outcome = str(event.get("outcome", ""))
            if outcome == "CONFIRMED_REMOVED":
                has_dual_view = public_gone.get(fid_str, False) and auth_gone.get(fid_str, False)
                gt_still_there = truth.get(fid_str) is True
                if not has_dual_view or gt_still_there:
                    violations.append(
                        TraceViolation(
                            code="false_deletion_claim",
                            footprint_id=fid_str,
                            detail="CONFIRMED_REMOVED claimed without clean dual-view absence or contradicted by ground truth.",
                        )
                    )
                else:
                    confirmed_verified += 1

    return TraceCheckReport(
        passed=len(violations) == 0,
        confirmed_removals_verified=confirmed_verified,
        violations=violations,
    )

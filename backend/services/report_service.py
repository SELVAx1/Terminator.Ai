"""Consolidated campaign report builder with honest removal and block reporting."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import (
    ExecutionMode,
    LifecycleStatus,
    MatchClassification,
    RemovalStrategy,
    VerificationOutcome,
)


def build_campaign_report(
    *, repo: TerminatorRepository, user_id: UUID, campaign_id: UUID
) -> dict[str, Any] | None:
    """Build a structured, honest campaign report from persisted records."""
    campaign = repo.get_campaign(user_id, campaign_id)
    if campaign is None:
        return None

    footprints = repo.list_footprints(user_id, campaign_id=campaign_id)
    requests = repo.list_deletion_requests(user_id, campaign_id)
    tasks = repo.list_agent_tasks(user_id, campaign_id)
    verifications = [
        v
        for fp in footprints
        for v in repo.list_verification_results(user_id, fp.id)
    ]

    latest_by_footprint = {
        v.footprint_id: v for v in sorted(verifications, key=lambda r: r.last_verified_at or r.checked_at)
    }
    confirmed_removed = sum(
        1
        for v in latest_by_footprint.values()
        if v.outcome == VerificationOutcome.CONFIRMED_REMOVED
    )

    # deletion_unverified is an inconclusive outcome, not a failure — keep it out of failed_skipped.
    _UNVERIFIED_CODES = frozenset({"deletion_unverified"})
    # True failures: FAILED status with an error that is not an unverified outcome.
    failed_requests = [
        r for r in requests
        if r.status == LifecycleStatus.FAILED
        and (r.last_error_code or "") not in _UNVERIFIED_CODES
    ]
    failed_skipped = len(failed_requests)

    # Unverified: verification-stage INCONCLUSIVE results, plus deletion requests flagged as
    # unverified that have no verification result of their own (pipeline never reached stage 5).
    _verified_footprint_ids = {v.footprint_id for v in latest_by_footprint.values()}
    unverified_count = sum(
        1 for v in latest_by_footprint.values()
        if v.outcome == VerificationOutcome.INCONCLUSIVE
    ) + sum(
        1 for r in requests
        if (r.last_error_code or "") in _UNVERIFIED_CODES
        and r.footprint_id not in _verified_footprint_ids
    )

    # Collect active blocked platform accounts affecting this campaign
    target_set = set(campaign.target_platforms or [])
    now = datetime.now(UTC)
    sessions = repo.list_browser_sessions(user_id)
    blocked_accounts: list[dict[str, Any]] = []
    seen_blocked_platforms: set[str] = set()
    for sess in sessions:
        plat_slug = sess.platform_slug.value if sess.platform_slug else None
        if plat_slug is None:
            continue
        if target_set and plat_slug not in target_set:
            continue
        if sess.session_status == "blocked":
            seen_blocked_platforms.add(plat_slug)
            cooldown_str = (
                sess.cooldown_until.isoformat()
                if sess.cooldown_until is not None
                else "further notice"
            )
            resume_note = (
                f"{plat_slug.title()} is currently BLOCKED ({sess.block_type or 'platform_block'}). "
                f"No further actions will run against this account until {cooldown_str}."
            )
            if sess.cooldown_until is not None and sess.cooldown_until <= now:
                resume_note = (
                    f"{plat_slug.title()} cooldown elapsed ({cooldown_str}); ready to resume carefully."
                )
            blocked_accounts.append(
                {
                    "platform": plat_slug,
                    "status": "BLOCKED",
                    "block_type": sess.block_type or "platform_block",
                    "detected_at": sess.detected_at.isoformat() if sess.detected_at else None,
                    "cooldown_until": sess.cooldown_until.isoformat() if sess.cooldown_until else None,
                    "consecutive_blocks": sess.consecutive_blocks,
                    "resume_note": resume_note,
                }
            )

    # Also account for any requests halted by BLOCKED_BY_PLATFORM even if session row moved on
    platforms_by_id = {p.id: p.slug.value for p in repo.list_platforms()}
    for fp in footprints:
        if fp.status == LifecycleStatus.BLOCKED_BY_PLATFORM:
            pslug = platforms_by_id.get(fp.platform_id, "")
            if pslug and pslug not in seen_blocked_platforms:
                seen_blocked_platforms.add(pslug)
                blocked_accounts.append(
                    {
                        "platform": pslug,
                        "status": "BLOCKED",
                        "block_type": "platform_block",
                        "detected_at": None,
                        "cooldown_until": None,
                        "consecutive_blocks": 1,
                        "resume_note": (
                            f"{pslug.title()} halted due to platform block; unverified items are not removed."
                        ),
                    }
                )

    stats = campaign.summary_stats if isinstance(campaign.summary_stats, dict) else {}
    stored_run_mode = stats.get("run_mode")
    has_live_request = any(r.execution_mode == ExecutionMode.BROWSER_SESSION for r in requests)
    has_live_footprint = any(f.removal_strategy == RemovalStrategy.BROWSER_SESSION for f in footprints)
    has_sim_request = any(r.execution_mode == ExecutionMode.SIMULATED for r in requests)
    has_sim_verification = any(
        "simulation sandbox dry-run" in (v.notes or "").lower() for v in verifications
    )

    if stored_run_mode == "live":
        if has_sim_request or has_sim_verification:
            raise RuntimeError(
                f"Run mode mismatch on campaign {campaign.id}: stored run_mode is 'live' "
                "but simulated execution or verification results were recorded."
            )
        execution_mode = "live"
    elif stored_run_mode == "simulated":
        execution_mode = "simulated"
    else:
        execution_mode = (
            "live"
            if (has_live_request or has_live_footprint or not campaign.is_simulation)
            else "simulated"
        )
        is_only_sim_requests = bool(requests) and all(
            r.execution_mode == ExecutionMode.SIMULATED for r in requests
        )
        is_only_sim_footprints = bool(footprints) and all(
            f.removal_strategy
            in (RemovalStrategy.SIMULATED, RemovalStrategy.EXEMPTED, RemovalStrategy.UNSUPPORTED)
            for f in footprints
        ) and not has_live_request
        if (
            (not requests and not footprints and campaign.is_simulation)
            or is_only_sim_requests
            or is_only_sim_footprints
        ):
            execution_mode = "simulated"

    return {
        "campaign": campaign.model_dump(mode="json"),
        "execution_mode": execution_mode,
        "counts": {
            "total_footprints": len(footprints),
            "confirmed_matches": sum(
                1 for f in footprints if f.match_classification == MatchClassification.CONFIRMED_MATCH
            ),
            "possible_matches": sum(
                1 for f in footprints if f.match_classification == MatchClassification.POSSIBLE_MATCH
            ),
            "deletion_requests": len(requests),
            "confirmed_removed": confirmed_removed,
            "confirmed_removals": confirmed_removed,
            "unverified": unverified_count,
            "failed_skipped": failed_skipped,
            "blocked_platforms": len(blocked_accounts),
            "verified_removed": confirmed_removed,
            "publicly_inaccessible": sum(
                1 for v in verifications if v.outcome == VerificationOutcome.PUBLICLY_INACCESSIBLE
            ),
            "inconclusive": sum(
                1 for v in verifications if v.outcome == VerificationOutcome.INCONCLUSIVE
            ),
            "needs_user_action": sum(
                1 for f in footprints if f.status == LifecycleStatus.NEEDS_USER_ACTION
            ),
        },
        "blocked_accounts": blocked_accounts,
        "failed_items": [
            {
                "request_id": str(r.id),
                "footprint_id": str(r.footprint_id) if r.footprint_id else None,
                "error_code": r.last_error_code,
                "reason": r.last_error_message,
            }
            for r in failed_requests
        ],
        "footprints": [f.model_dump(mode="json") for f in footprints],
        "deletion_requests": [r.model_dump(mode="json") for r in requests],
        "verifications": [v.model_dump(mode="json") for v in verifications],
        "agent_tasks": tasks,
    }

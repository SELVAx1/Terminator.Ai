"""Explicit user consent endpoints."""

import asyncio
import logging
import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from agents.shared.schemas.workflow import AgentStageResult
from backend.api.deps import (
    get_audit_service,
    get_conversation_service,
    get_event_bus,
    get_repository,
    get_tool_gateway,
)
from backend.config import Settings, get_settings
from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import (
    ApproveCardRequest,
    ConsentActionType,
    ConsentGrantRequest,
    ConsentRead,
    LifecycleStatus,
    MessageRole,
    MessageType,
    PlatformSlug,
)
from backend.security.auth import AuthenticatedUser, get_current_user
from backend.security.consent_guard import ConsentViolationError
from backend.services.audit_service import AuditService
from backend.services.conversation_service import ConversationService
from backend.services.event_bus import CampaignEventBus
from backend.services.framework_comparison import record_framework_stage
from backend.tools.gateway import ToolAuthorizationError, ToolGateway

router = APIRouter(prefix="/consents", tags=["consents"])
logger = logging.getLogger(__name__)
_BACKGROUND_JOBS: set[asyncio.Task[None]] = set()


@router.get("/jobs/{job_id}")
async def get_execution_job(
    job_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    job = repo.get_execution_job(user.user_id, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Execution job not found.")
    return job


@router.get("/{campaign_id}", response_model=list[ConsentRead])
async def list_campaign_consents(
    campaign_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_consents(user.user_id, campaign_id)


@router.post("", response_model=ConsentRead, status_code=status.HTTP_201_CREATED)
async def grant_consent(
    payload: ConsentGrantRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    audit: AuditService = Depends(get_audit_service),
):
    if payload.campaign_id is not None:
        campaign = repo.get_campaign(user.user_id, payload.campaign_id)
        if campaign is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")

    if payload.action_type == ConsentActionType.CONTENT_REMOVAL:
        if payload.campaign_id is None or payload.approval_card_id is None:
            audit.log_user_action(
                user_id=user.user_id,
                action="consent.grant",
                resource_type="approval_token",
                resource_id=payload.campaign_id or user.user_id,
                decision="denied",
                reason="content_removal consent requires a server-issued approval_card_id.",
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="content_removal consent requires a valid server-issued approval_card_id.",
            )
        consent = repo.consume_approval_and_grant_consent(
            user_id=user.user_id,
            campaign_id=payload.campaign_id,
            action_type=payload.action_type,
            requested_footprint_ids=payload.footprint_ids,
            approval_card_id=payload.approval_card_id,
            consent_text_version=payload.consent_text_version,
            expires_in_hours=payload.expires_in_hours,
        )
        if consent is None:
            audit.log_user_action(
                user_id=user.user_id,
                action="consent.grant",
                resource_type="approval_token",
                resource_id=payload.approval_card_id,
                decision="denied",
                reason="Invalid, expired, reused, action-mismatched, or footprint-mismatched approval_card_id.",
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid, expired, already-used, or mismatched approval_card_id.",
            )
        audit.log_user_action(
            user_id=user.user_id,
            action="consent.grant",
            resource_type="consent",
            resource_id=consent.id,
            metadata={
                "action_type": consent.action_type.value,
                "approval_card_id": str(consent.approval_card_id),
            },
        )
        return consent

    platform_slug = None
    if payload.action_type == ConsentActionType.ACCOUNT_DELETION:
        if payload.vault_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="vault_id is required for account_deletion consent.",
            )
        vault_rows = repo.list_vault_statuses(user.user_id)
        vault_row = next((v for v in vault_rows if v.id == payload.vault_id), None)
        if vault_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vault login not found.")
        platform_slug = vault_row.platform_slug

    consent = repo.grant_consent(
        user_id=user.user_id,
        payload=payload,
        platform_slug=platform_slug,
        account_label=str(payload.vault_id) if payload.vault_id else None,
    )
    audit.log_user_action(
        user_id=user.user_id,
        action="consent.grant",
        resource_type="consent",
        resource_id=consent.id,
        metadata={
            "action_type": consent.action_type.value,
            "confirmation_phrase_verified": consent.confirmation_phrase_verified,
        },
    )
    return consent


@router.post("/approve-card", status_code=status.HTTP_202_ACCEPTED)
async def approve_card_and_execute(
    payload: ApproveCardRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    gateway: ToolGateway = Depends(get_tool_gateway),
    bus: CampaignEventBus = Depends(get_event_bus),
    conv: ConversationService = Depends(get_conversation_service),
    audit: AuditService = Depends(get_audit_service),
    settings: Settings = Depends(get_settings),
):
    """Redeem one-shot confirm_token from an approval_card and enqueue async execution job."""
    campaign = repo.get_campaign(user.user_id, payload.campaign_id)
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")

    consent = repo.consume_approval_and_grant_consent(
        user_id=user.user_id,
        campaign_id=payload.campaign_id,
        action_type=ConsentActionType.CONTENT_REMOVAL,
        requested_footprint_ids=payload.footprint_ids,
        raw_token=payload.confirm_token,
        consent_text_version=payload.consent_text_version,
    )
    if consent is None:
        audit.log_user_action(
            user_id=user.user_id,
            action="consent.approve_card",
            resource_type="approval_token",
            resource_id=payload.campaign_id,
            decision="denied",
            reason="Invalid, expired, reused, or out-of-scope confirm_token.",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid, expired, or already-used approval confirmation token.",
        )
    audit.log_user_action(
        user_id=user.user_id,
        action="consent.approve_card",
        resource_type="consent",
        resource_id=consent.id,
        metadata={"footprint_count": len(payload.footprint_ids)},
    )

    job = repo.create_execution_job(
        user_id=user.user_id,
        campaign_id=payload.campaign_id,
        consent_id=consent.id,
        footprint_ids=payload.footprint_ids,
    )
    job_id = UUID(str(job["id"]))

    async def _run_job() -> None:
        t_exec = time.perf_counter()
        repo.update_execution_job(
            user.user_id, job_id, {"status": "running", "attempt_count": 1}
        )
        platforms_by_id = {p.id: p.slug for p in repo.list_platforms()}
        executed_requests = []
        aborted = False
        pause_reason: str | None = None
        last_error: str | None = None
        blocked_platforms: set[PlatformSlug] = set()
        touched_platforms: set[PlatformSlug] = set()
        try:
            for idx, fid in enumerate(payload.footprint_ids, start=1):
                fp = repo.get_footprint(user.user_id, fid)
                if fp is None:
                    repo.update_execution_job(user.user_id, job_id, {"processed_items": idx})
                    continue
                slug = platforms_by_id.get(fp.platform_id, PlatformSlug.TWITTER)
                touched_platforms.add(slug)
                try:
                    req = await gateway.execute_supported_content_removal(
                        user_id=user.user_id,
                        campaign_id=payload.campaign_id,
                        footprint_id=fid,
                        consent_id=consent.id,
                        platform_slug=slug,
                    )
                    executed_requests.append(req)
                    if req.status == LifecycleStatus.NEEDS_USER_ACTION:
                        aborted = True
                        pause_reason = "needs_user_challenge"
                        sess = repo.get_browser_session(user.user_id, slug)
                        msg = repo.create_campaign_message(
                            user_id=user.user_id,
                            campaign_id=payload.campaign_id,
                            role=MessageRole.SYSTEM,
                            message_type=MessageType.CHALLENGE_CARD,
                            payload={
                                "platform": slug.value,
                                "reason": sess.challenge_reason if sess else "challenge",
                                "sanitized_url": sess.challenge_url if sess else "",
                                "session_status": "needs_user",
                                "live_session_url": f"/sessions/{slug.value}/challenge",
                            },
                        )
                        await bus.publish(
                            user_id=user.user_id,
                            campaign_id=payload.campaign_id,
                            event_type=MessageType.CHALLENGE_CARD.value,
                            data=msg.model_dump(mode="json"),
                        )
                        repo.update_execution_job(
                            user.user_id,
                            job_id,
                            {"processed_items": idx, "pause_reason": pause_reason},
                        )
                        break
                    if req.status == LifecycleStatus.BLOCKED_BY_PLATFORM:
                        aborted = True
                        pause_reason = "blocked_by_platform"
                        blocked_platforms.add(slug)
                        sess = repo.get_browser_session(user.user_id, slug)
                        cooldown_str = (
                            sess.cooldown_until.isoformat()
                            if sess and sess.cooldown_until
                            else "24 hours"
                        )
                        prog_block = repo.create_campaign_message(
                            user_id=user.user_id,
                            campaign_id=payload.campaign_id,
                            role=MessageRole.SYSTEM,
                            message_type=MessageType.PROGRESS_UPDATE,
                            payload={
                                "stage": "execution",
                                "status": "halted",
                                "platform": slug.value,
                                "message": (
                                    f"{slug.value.title()} session entered BLOCKED cooldown "
                                    f"({sess.block_type if sess else 'platform_block'}). "
                                    f"Remaining actions halted; no actions will run until {cooldown_str}."
                                ),
                            },
                        )
                        await bus.publish(
                            user_id=user.user_id,
                            campaign_id=payload.campaign_id,
                            event_type=MessageType.PROGRESS_UPDATE.value,
                            data=prog_block.model_dump(mode="json"),
                        )
                        repo.update_execution_job(
                            user.user_id,
                            job_id,
                            {"processed_items": idx, "pause_reason": pause_reason},
                        )
                        break
                    if req.status == LifecycleStatus.SUBMITTED:
                        await gateway.verify_footprint_removal(
                            user_id=user.user_id,
                            campaign_id=payload.campaign_id,
                            footprint_id=fid,
                            platform_slug=slug,
                            deletion_request_id=req.id,
                        )
                except (ConsentViolationError, ToolAuthorizationError) as exc:
                    aborted = True
                    last_error = str(exc)
                    repo.update_execution_job(
                        user.user_id,
                        job_id,
                        {
                            "status": "failed",
                            "processed_items": idx,
                            "last_error": last_error,
                        },
                    )
                    return

                repo.update_execution_job(user.user_id, job_id, {"processed_items": idx})
                prog = repo.create_campaign_message(
                    user_id=user.user_id,
                    campaign_id=payload.campaign_id,
                    role=MessageRole.SYSTEM,
                    message_type=MessageType.PROGRESS_UPDATE,
                    payload={
                        "stage": "execution",
                        "status": "running",
                        "job_id": str(job_id),
                        "counts": {"processed": idx, "total": len(payload.footprint_ids)},
                        "message": f"Processed {idx} of {len(payload.footprint_ids)} approved item(s).",
                    },
                )
                await bus.publish(
                    user_id=user.user_id,
                    campaign_id=payload.campaign_id,
                    event_type=MessageType.PROGRESS_UPDATE.value,
                    data=prog.model_dump(mode="json"),
                )

            if not aborted and not blocked_platforms and not campaign.is_simulation:
                # Reset consecutive_blocks only after a completed post-cooldown run with zero blocks
                sess_mgr = conv._gateway._connectors
                for slug in touched_platforms:
                    conn = sess_mgr.get(slug)
                    if hasattr(conn, "_sessions"):
                        existing_sess = repo.get_browser_session(user.user_id, slug)
                        if existing_sess is not None and existing_sess.consecutive_blocks > 0:
                            conn._sessions.mark_clean_run_completed(user.user_id, slug)

            if aborted and any(r.status == LifecycleStatus.SUBMITTED for r in executed_requests):
                repo.update_campaign_status(
                    user.user_id, payload.campaign_id, LifecycleStatus.PARTIALLY_COMPLETED
                )
            elif blocked_platforms:
                repo.update_campaign_status(
                    user.user_id, payload.campaign_id, LifecycleStatus.BLOCKED_BY_PLATFORM
                )
            elif not aborted and executed_requests:
                all_verified = all(
                    (
                        (fp := repo.get_footprint(user.user_id, r.footprint_id)) is not None
                        and fp.status == LifecycleStatus.VERIFIED
                    )
                    for r in executed_requests
                    if r.footprint_id
                )
                repo.update_campaign_status(
                    user.user_id,
                    payload.campaign_id,
                    LifecycleStatus.VERIFIED if all_verified else LifecycleStatus.SUBMITTED,
                )

            exec_latency = max(1, int((time.perf_counter() - t_exec) * 1000))
            record_framework_stage(
                repo=repo,
                settings=settings,
                user_id=user.user_id,
                campaign_id=payload.campaign_id,
                stage=AgentStageResult(
                    agent_name="deletion_execution",
                    status="completed" if not aborted else "failed",
                    latency_ms=exec_latency,
                    tool_calls=[
                        {
                            "tool": "execute_supported_content_removal",
                            "executed": len(executed_requests),
                            "aborted": aborted,
                        }
                    ],
                ),
            )
            record_framework_stage(
                repo=repo,
                settings=settings,
                user_id=user.user_id,
                campaign_id=payload.campaign_id,
                stage=AgentStageResult(
                    agent_name="verification",
                    status="completed",
                    latency_ms=max(1, exec_latency // 3),
                    tool_calls=[
                        {
                            "tool": "verify_footprint_removal",
                            "checked": sum(
                                1 for r in executed_requests if r.status == LifecycleStatus.SUBMITTED
                            ),
                        }
                    ],
                ),
            )
            record_framework_stage(
                repo=repo,
                settings=settings,
                user_id=user.user_id,
                campaign_id=payload.campaign_id,
                stage=AgentStageResult(
                    agent_name="orchestrator",
                    status="completed" if not aborted else "partial",
                    latency_ms=exec_latency,
                    tool_calls=[{"tool": "consolidate_report"}],
                ),
            )

            result_msg = await conv.emit_result_card(
                user_id=user.user_id, campaign_id=payload.campaign_id
            )
            final_status = "paused" if aborted else "completed"
            repo.update_execution_job(
                user.user_id,
                job_id,
                {
                    "status": final_status,
                    "pause_reason": pause_reason,
                    "last_error": last_error,
                    "result_summary": {
                        "executed_count": len(executed_requests),
                        "aborted": aborted,
                        "result_message": (
                            result_msg.model_dump(mode="json") if result_msg else None
                        ),
                    },
                },
            )
        except Exception as exc:
            logger.exception("Execution job %s failed", job_id)
            repo.update_execution_job(
                user.user_id,
                job_id,
                {
                    "status": "failed",
                    "last_error": str(exc),
                },
            )

    task = asyncio.create_task(_run_job())
    _BACKGROUND_JOBS.add(task)
    task.add_done_callback(_BACKGROUND_JOBS.discard)

    return {
        "job_id": str(job_id),
        "status": "queued",
        "consent_id": str(consent.id),
        "total_items": len(payload.footprint_ids),
    }

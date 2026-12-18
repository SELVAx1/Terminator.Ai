"""Browser session challenge queue (NEEDS_USER) and direct OTP/challenge submission endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import (
    get_audit_service,
    get_connector_registry,
    get_event_bus,
    get_repository,
    get_session_manager,
)
from backend.database.repositories import TerminatorRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import PLATFORM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import (
    BrowserSessionRead,
    ChallengeSubmitRequest,
    LoginOutcome,
    MessageRole,
    MessageType,
    PlatformSlug,
)
from backend.security.auth import AuthenticatedUser, get_current_user
from backend.services.audit_service import AuditService
from backend.services.event_bus import CampaignEventBus

router = APIRouter(prefix="/sessions", tags=["browser_sessions"])


@router.get("", response_model=list[BrowserSessionRead])
async def list_user_sessions(
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_browser_sessions(user.user_id)


@router.post("/{platform}/challenge")
async def resolve_session_challenge(
    platform: PlatformSlug,
    payload: ChallengeSubmitRequest,
    campaign_id: UUID | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    session_manager: SessionManager = Depends(get_session_manager),
    registry: SocialConnectorRegistry = Depends(get_connector_registry),
    audit: AuditService = Depends(get_audit_service),
    bus: CampaignEventBus = Depends(get_event_bus),
):
    """Forward user-entered OTP/challenge completion directly to the live page (never logged or sent to models)."""
    sess = repo.get_browser_session(user.user_id, platform)
    if sess is None or sess.session_status != "needs_user":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No pending NEEDS_USER challenge for this platform.",
        )

    selectors = PLATFORM_SELECTORS[platform]
    try:
        page = await session_manager.submit_challenge_code(
            user_id=user.user_id,
            platform=platform,
            code=payload.code,
            challenge_input_selector=selectors.challenge_code_input,
            challenge_submit_selector=selectors.challenge_submit_button,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    connector = registry.get(platform)
    if isinstance(connector, BrowserSessionConnector):
        res = await connector.classify_page_state(page)
        if res.outcome == LoginOutcome.LOGGED_IN:
            session_manager.mark_active(user.user_id, platform)
            audit.log_user_action(
                user_id=user.user_id,
                action="session.challenge_resolved",
                resource_type="browser_session",
                resource_id=sess.id,
                metadata={"platform": platform.value},
            )
            if campaign_id is not None and repo.get_campaign(user.user_id, campaign_id) is not None:
                prog = repo.create_campaign_message(
                    user_id=user.user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.SYSTEM,
                    message_type=MessageType.PROGRESS_UPDATE,
                    payload={
                        "stage": "challenge",
                        "status": "completed",
                        "platform": platform.value,
                        "message": f"{platform.value.title()} verification challenge completed in live session.",
                    },
                )
                await bus.publish(
                    user_id=user.user_id,
                    campaign_id=campaign_id,
                    event_type=MessageType.PROGRESS_UPDATE.value,
                    data=prog.model_dump(mode="json"),
                )
            return {"platform": platform.value, "outcome": LoginOutcome.LOGGED_IN.value}
        if res.outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
            session_manager.mark_blocked(
                user.user_id,
                platform,
                reason=res.reason or "blocked",
                block_type="challenge_block",
            )
            return {"platform": platform.value, "outcome": LoginOutcome.BLOCKED_BY_PLATFORM.value}
        return {"platform": platform.value, "outcome": res.outcome.value, "reason": res.reason}

    session_manager.mark_active(user.user_id, platform)
    if campaign_id is not None and repo.get_campaign(user.user_id, campaign_id) is not None:
        prog = repo.create_campaign_message(
            user_id=user.user_id,
            campaign_id=campaign_id,
            role=MessageRole.SYSTEM,
            message_type=MessageType.PROGRESS_UPDATE,
            payload={
                "stage": "challenge",
                "status": "completed",
                "platform": platform.value,
                "message": f"{platform.value.title()} verification challenge completed in live session.",
            },
        )
        await bus.publish(
            user_id=user.user_id,
            campaign_id=campaign_id,
            event_type=MessageType.PROGRESS_UPDATE.value,
            data=prog.model_dump(mode="json"),
        )
    return {"platform": platform.value, "outcome": LoginOutcome.LOGGED_IN.value}

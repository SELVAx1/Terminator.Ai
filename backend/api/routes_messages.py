"""Conversational thread endpoints (POST /messages + GET /events SSE stream)."""

import asyncio
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from backend.api.deps import (
    get_audit_service,
    get_conversation_service,
    get_event_bus,
    get_repository,
)
from backend.config import Settings, get_settings
from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    CampaignMessageRead,
    CampaignRead,
    CreateThreadRequest,
    MessageRole,
    MessageType,
    PlatformSlug,
    PostMessageRequest,
)
from backend.security.auth import AuthenticatedUser, decode_supabase_jwt, get_current_user
from backend.services.audit_service import AuditService
from backend.services.conversation_service import ConversationService, extract_platforms
from backend.services.event_bus import CampaignEventBus

router = APIRouter(prefix="/campaigns", tags=["campaign_conversation"])


@router.post("/threads", response_model=CampaignRead, status_code=status.HTTP_201_CREATED)
async def create_campaign_thread(
    payload: CreateThreadRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    audit: AuditService = Depends(get_audit_service),
    conv: ConversationService = Depends(get_conversation_service),
    settings: Settings = Depends(get_settings),
):
    """Create a campaign thread and seed its initial agent greeting or process initial prompt."""
    framework = AgentFramework(settings.agent_framework)
    initial_targets = (
        extract_platforms(payload.initial_message, payload.target_platforms)
        if payload.initial_message
        else payload.target_platforms
    )
    create_kwargs: dict[str, object] = {
        "title": payload.title,
        "target_platforms": initial_targets,
        "is_simulation": payload.is_simulation,
    }
    if "live_platforms" in payload.model_fields_set:
        create_kwargs["live_platforms"] = payload.live_platforms
    campaign = repo.create_campaign(
        user.user_id,
        CampaignCreate(**create_kwargs),  # type: ignore[arg-type]
        framework,
    )
    audit.log_user_action(
        user_id=user.user_id,
        action="campaign.thread_create",
        resource_type="erasure_campaign",
        resource_id=campaign.id,
        metadata={"framework": framework.value, "platforms": campaign.target_platforms},
    )
    repo.create_campaign_message(
        user_id=user.user_id,
        campaign_id=campaign.id,
        role=MessageRole.AGENT,
        message_type=MessageType.AGENT_QUESTION,
        payload={
            "prompt": (
                "Which social platforms, @usernames, or profile URLs should I scan first?"
            ),
            "expected_fields": ["platforms", "usernames", "profile_urls"],
            "quick_replies": [
                "Scan my Twitter (X) profile",
                "Scan my Instagram posts",
                "Scan Facebook and Reddit",
            ],
        },
    )
    if payload.initial_message:
        await conv.process_user_message(
            user_id=user.user_id,
            campaign_id=campaign.id,
            text=payload.initial_message,
        )
    return repo.get_campaign(user.user_id, campaign.id) or campaign


@router.get("/{campaign_id}/messages", response_model=list[CampaignMessageRead])
async def list_campaign_messages(
    campaign_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    campaign = repo.get_campaign(user.user_id, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")
    return repo.list_campaign_messages(user.user_id, campaign_id)


@router.post("/{campaign_id}/messages", response_model=list[CampaignMessageRead])
async def post_campaign_message(
    campaign_id: UUID,
    payload: PostMessageRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    conv: ConversationService = Depends(get_conversation_service),
):
    campaign = repo.get_campaign(user.user_id, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")
    if payload.is_simulation is not None or payload.live_platforms is not None:
        next_sim = (
            payload.is_simulation
            if payload.is_simulation is not None
            else campaign.is_simulation
        )
        existing_live = (
            [PlatformSlug(p) for p in campaign.summary_stats.get("live_platforms", [])]
            if isinstance(campaign.summary_stats, dict)
            else []
        )
        next_live = (
            payload.live_platforms if payload.live_platforms is not None else existing_live
        )
        repo.update_campaign_mode(
            user.user_id,
            campaign_id,
            is_simulation=next_sim,
            live_platforms=next_live,
        )
    return await conv.process_user_message(
        user_id=user.user_id,
        campaign_id=campaign_id,
        text=payload.text,
    )


@router.get("/{campaign_id}/events")
async def stream_campaign_events(
    campaign_id: UUID,
    request: Request,
    since_id: int = Query(default=0, ge=0),
    repo: TerminatorRepository = Depends(get_repository),
    bus: CampaignEventBus = Depends(get_event_bus),
    settings: Settings = Depends(get_settings),
):
    """Server-Sent Events stream with header-only JWT auth and subscribe-then-replay cursor deduplication."""
    if request.query_params.get("access_token") is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Query-string access tokens are not accepted; use the Authorization header.",
        )
    auth_header = request.headers.get("Authorization", "")
    raw_jwt = auth_header[7:] if auth_header.lower().startswith("bearer ") else ""
    if not raw_jwt:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token.")

    user = decode_supabase_jwt(raw_jwt, settings)
    campaign = repo.get_campaign(user.user_id, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")

    last_header = request.headers.get("Last-Event-ID", "").strip()
    after_id = int(last_header) if last_header.isdigit() else since_id
    queue, replayed, high_water = bus.subscribe_and_replay(
        user_id=user.user_id,
        campaign_id=campaign_id,
        after_id=after_id,
    )

    async def event_generator():
        try:
            yield f"event: connected\ndata: {json.dumps({'campaign_id': str(campaign_id)})}\n\n"
            for item in replayed:
                yield f"id: {item['id']}\nevent: {item['event']}\ndata: {json.dumps(item['data'])}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15.0)
                    if int(item.get("id", 0)) <= high_water:
                        continue
                    yield f"id: {item['id']}\nevent: {item['event']}\ndata: {json.dumps(item['data'])}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            bus.unsubscribe(user.user_id, campaign_id, queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

"""Campaign management, discovery, execution, and verification endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.api.deps import get_audit_service, get_repository, get_tool_gateway
from backend.config import Settings, get_settings
from backend.database.repositories import TerminatorRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    CampaignModeUpdate,
    CampaignRead,
    ContentType,
    DeletionRequestRead,
    LifecycleStatus,
    PlatformSlug,
    VerificationResultRead,
)
from backend.security.auth import AuthenticatedUser, get_current_user
from backend.security.consent_guard import ConsentViolationError
from backend.services.agent_runner_factory import get_agent_runner
from backend.services.audit_service import AuditService
from backend.services.framework_comparison import build_framework_comparison_report
from backend.services.report_service import build_campaign_report
from backend.tools.gateway import ToolAuthorizationError, ToolGateway

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


class DiscoverRequest(BaseModel):
    usernames: list[str] = Field(default_factory=list)
    profile_urls: list[str] = Field(default_factory=list)


class ExecuteRemovalRequest(BaseModel):
    footprint_id: UUID
    consent_id: UUID
    platform: PlatformSlug


class VerifyFootprintRequest(BaseModel):
    footprint_id: UUID
    platform: PlatformSlug
    deletion_request_id: UUID | None = None


@router.get("", response_model=list[CampaignRead])
async def list_campaigns(
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_campaigns(user.user_id)


@router.post("", response_model=CampaignRead, status_code=status.HTTP_201_CREATED)
async def create_campaign(
    payload: CampaignCreate,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    audit: AuditService = Depends(get_audit_service),
    settings: Settings = Depends(get_settings),
):
    framework = AgentFramework(settings.agent_framework)
    campaign = repo.create_campaign(user.user_id, payload, framework)
    audit.log_user_action(
        user_id=user.user_id,
        action="campaign.create",
        resource_type="erasure_campaign",
        resource_id=campaign.id,
        metadata={"framework": framework.value, "platforms": campaign.target_platforms},
    )
    return campaign


@router.get("/frameworks/compare")
async def compare_frameworks(
    campaign_id: UUID | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    settings: Settings = Depends(get_settings),
):
    """Return simulated single-pipeline telemetry and advisory provider adapter details."""
    return await build_framework_comparison_report(
        repo=repo,
        settings=settings,
        user_id=user.user_id,
        campaign_id=campaign_id,
    )


@router.get("/{campaign_id}", response_model=CampaignRead)
async def get_campaign(
    campaign_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    campaign = repo.get_campaign(user.user_id, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")
    return campaign


@router.patch("/{campaign_id}/mode", response_model=CampaignRead)
async def update_campaign_mode(
    campaign_id: UUID,
    payload: CampaignModeUpdate,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    updated = repo.update_campaign_mode(
        user.user_id,
        campaign_id,
        is_simulation=payload.is_simulation,
        live_platforms=payload.live_platforms,
    )
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")
    return updated


@router.post("/{campaign_id}/discover")
async def run_campaign_discovery(
    campaign_id: UUID,
    payload: DiscoverRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    gateway: ToolGateway = Depends(get_tool_gateway),
):
    campaign = repo.get_campaign(user.user_id, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")

    discovered_total = 0
    for slug_str in campaign.target_platforms:
        slug = PlatformSlug(slug_str)
        items = await gateway.discover_platform_footprints(
            user_id=user.user_id,
            campaign_id=campaign_id,
            platform_slug=slug,
            usernames=payload.usernames,
            profile_urls=payload.profile_urls,
        )
        for entry in items:
            item = DiscoveredItem(
                external_item_id=entry["external_item_id"],
                content_type=ContentType(entry["content_type"]),
                source_url=entry["source_url"],
                text_content=entry["untrusted_text"],
                author_id=entry["author_id"],
                author_handle=entry["author_handle"],
                metadata=entry["metadata"],
            )
            fp_id = UUID(entry["footprint_id"])
            gateway.classify_and_match_footprint(
                user_id=user.user_id,
                campaign_id=campaign_id,
                footprint_id=fp_id,
                item=item,
            )
            gateway.create_removal_plan_for_footprint(
                user_id=user.user_id,
                campaign_id=campaign_id,
                footprint_id=fp_id,
                platform_slug=slug,
            )
        discovered_total += len(items)

    gateway.detect_duplicates(user_id=user.user_id, campaign_id=campaign_id)
    gateway.transition_campaign_status(
        user_id=user.user_id,
        campaign_id=campaign_id,
        target_status=LifecycleStatus.PLANNED,
    )
    return {"campaign_id": str(campaign_id), "discovered_count": discovered_total, "status": "PLANNED"}


@router.post("/{campaign_id}/execute", response_model=DeletionRequestRead)
async def execute_campaign_removal(
    campaign_id: UUID,
    payload: ExecuteRemovalRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    gateway: ToolGateway = Depends(get_tool_gateway),
):
    try:
        return await gateway.execute_supported_content_removal(
            user_id=user.user_id,
            campaign_id=campaign_id,
            footprint_id=payload.footprint_id,
            consent_id=payload.consent_id,
            platform_slug=payload.platform,
        )
    except (ConsentViolationError, ToolAuthorizationError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.post("/{campaign_id}/verify", response_model=VerificationResultRead)
async def verify_campaign_footprint(
    campaign_id: UUID,
    payload: VerifyFootprintRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    gateway: ToolGateway = Depends(get_tool_gateway),
):
    try:
        return await gateway.verify_footprint_removal(
            user_id=user.user_id,
            campaign_id=campaign_id,
            footprint_id=payload.footprint_id,
            platform_slug=payload.platform,
            deletion_request_id=payload.deletion_request_id,
        )
    except ToolAuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get("/{campaign_id}/requests", response_model=list[DeletionRequestRead])
async def list_campaign_requests(
    campaign_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_deletion_requests(user.user_id, campaign_id)


@router.post("/{campaign_id}/run")
async def run_campaign(
    campaign_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    gateway: ToolGateway = Depends(get_tool_gateway),
    settings: Settings = Depends(get_settings),
):
    campaign = repo.get_campaign(user.user_id, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")
    runner = get_agent_runner(settings, repo=repo, gateway=gateway)
    result = await runner.run(str(user.user_id), str(campaign_id), "Run campaign workflow")
    return result


@router.get("/{campaign_id}/tasks")
async def list_campaign_agent_tasks(
    campaign_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_agent_tasks(user.user_id, campaign_id)


@router.get("/{campaign_id}/report")
async def get_campaign_report(
    campaign_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    report = build_campaign_report(repo=repo, user_id=user.user_id, campaign_id=campaign_id)
    if report is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")
    return report


@router.get("/audit/logs")
async def get_user_audit_logs(
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_audit_logs(user.user_id)

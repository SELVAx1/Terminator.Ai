"""Discovered footprints listing endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query

from backend.api.deps import get_repository
from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import FootprintRead
from backend.security.auth import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/footprints", tags=["footprints"])


@router.get("", response_model=list[FootprintRead])
async def list_footprints(
    campaign_id: UUID | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_footprints(user.user_id, campaign_id=campaign_id)

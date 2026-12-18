"""Identity profile CRUD endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from backend.api.deps import get_audit_service, get_repository
from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import IdentityProfileCreate, IdentityProfileRead
from backend.security.auth import AuthenticatedUser, get_current_user
from backend.services.audit_service import AuditService

router = APIRouter(prefix="/profiles", tags=["identity_profiles"])


@router.get("", response_model=list[IdentityProfileRead])
async def list_profiles(
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
):
    return repo.list_identity_profiles(user.user_id)


@router.post("", response_model=IdentityProfileRead, status_code=status.HTTP_201_CREATED)
async def create_profile(
    payload: IdentityProfileCreate,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    audit: AuditService = Depends(get_audit_service),
):
    profile = repo.create_identity_profile(user.user_id, payload)
    audit.log_user_action(
        user_id=user.user_id,
        action="identity_profile.create",
        resource_type="identity_profile",
        resource_id=profile.id,
    )
    return profile


@router.delete("/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_profile(
    profile_id: UUID,
    user: AuthenticatedUser = Depends(get_current_user),
    repo: TerminatorRepository = Depends(get_repository),
    audit: AuditService = Depends(get_audit_service),
):
    deleted = repo.delete_identity_profile(user.user_id, profile_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Identity profile not found.")
    audit.log_user_action(
        user_id=user.user_id,
        action="identity_profile.delete",
        resource_type="identity_profile",
        resource_id=profile_id,
    )

"""Health and runtime metadata endpoints."""

from fastapi import APIRouter, Depends

from backend.api.deps import get_repository
from backend.config import Settings, get_settings
from backend.database.repositories import TerminatorRepository

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check(settings: Settings = Depends(get_settings)) -> dict[str, str]:
    return {
        "status": "ok",
        "service": "terminator-backend",
        "agent_framework": settings.agent_framework,
        "environment": settings.app_env,
    }


@router.get("/platforms")
async def list_platforms(repo: TerminatorRepository = Depends(get_repository)):
    """Return supported social platforms in priority order (Twitter/X -> Instagram -> Facebook -> Reddit)."""
    return repo.list_platforms()

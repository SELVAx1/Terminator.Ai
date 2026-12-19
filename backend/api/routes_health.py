"""Health and runtime metadata endpoints."""

from fastapi import APIRouter, Depends

from backend.api.deps import get_repository, get_session_manager
from backend.config import Settings, get_settings
from backend.database.repositories import TerminatorRepository
from backend.integrations.social_media.browser.session_manager import SessionManager

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check(
    settings: Settings = Depends(get_settings),
    session_manager: SessionManager = Depends(get_session_manager),
) -> dict[str, object]:
    return {
        "status": "ok",
        "service": "terminator-backend",
        "agent_framework": settings.agent_framework,
        "environment": settings.app_env,
        "interactive_browser_available": (
            not settings.browser_headless
            and session_manager.get_visible_page_factory() is not None
        ),
    }


@router.get("/platforms")
async def list_platforms(repo: TerminatorRepository = Depends(get_repository)):
    """Return supported social platforms in priority order (Twitter/X -> Instagram -> Facebook -> Reddit)."""
    return repo.list_platforms()

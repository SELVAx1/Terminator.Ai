"""Social media connector interface (Browser-Session Access Layer)."""

from abc import abstractmethod
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from backend.integrations.base_connector import BaseFootprintConnector
from backend.schemas.domain import ContentType, LoginOutcome, PlatformSlug, VerificationOutcome


class DiscoveredItem(BaseModel):
    external_item_id: str | None = None
    content_type: ContentType
    source_url: str
    text_content: str = ""
    author_handle: str | None = None
    author_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class DeletionAttemptResult(BaseModel):
    success: bool
    external_request_id: str | None = None
    status_note: str = ""
    error_code: str | None = None
    requires_user_action: bool = False
    challenge_reason: str | None = None
    challenge_url: str | None = None
    blocked_by_platform: bool = False
    login_outcome: LoginOutcome | None = None
    retry_after_seconds: int | None = None


class VerificationProbeResult(BaseModel):
    outcome: VerificationOutcome
    http_status: int | None = None
    api_confirmed_absent: bool | None = None
    notes: str = ""


class SocialConnector(BaseFootprintConnector):
    """Abstract base class for browser-session social media integrations."""

    platform_slug: PlatformSlug
    category: str = "social_media"

    @abstractmethod
    async def search_profile(
        self,
        *,
        username: str | None = None,
        profile_url: str | None = None,
        user_id: UUID | None = None,
    ) -> list[DiscoveredItem]:
        """Search candidate profiles via authenticated browser session."""
        raise NotImplementedError

    @abstractmethod
    async def discover_content(
        self,
        *,
        user_id: UUID,
        max_items: int = 50,
    ) -> list[DiscoveredItem]:
        """Discover user's posts, comments, or media via authenticated browser session."""
        raise NotImplementedError

    @abstractmethod
    async def delete_content(
        self,
        *,
        user_id: UUID,
        external_item_id: str,
        source_url: str,
    ) -> DeletionAttemptResult:
        """Delete user-owned content via 3-step confirmed UI transaction."""
        raise NotImplementedError

    @abstractmethod
    async def verify_item_removal(
        self,
        *,
        external_item_id: str | None,
        source_url: str,
        user_id: UUID | None = None,
    ) -> VerificationProbeResult:
        """Verify removal via dual-view check (authenticated view + public re-fetch)."""
        raise NotImplementedError

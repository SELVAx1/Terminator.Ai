"""Explicitly labelled simulator connector for evaluation and development testing."""

import logging
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

from backend.integrations.base_connector import CapabilitySupport, ConnectorCapabilities
from backend.integrations.social_media.base import (
    DeletionAttemptResult,
    DiscoveredItem,
    SocialConnector,
    VerificationProbeResult,
)
from backend.schemas.domain import ContentType, PlatformSlug, VerificationOutcome


class SimulatedSocialConnector(SocialConnector):
    """Deterministic simulation connector used strictly when is_simulation=True or in tests."""

    def __init__(
        self,
        platform_slug: PlatformSlug,
        priority_order: int,
        simulated_items: list[DiscoveredItem] | None = None,
        support_delete: bool = True,
        authenticated_handle: str | None = None,
    ) -> None:
        self.platform_slug = platform_slug
        self.slug = platform_slug.value
        self.priority_order = priority_order
        self._items = simulated_items or []
        self._deleted_ids: set[str] = set()
        self._support_delete = support_delete
        self._authenticated_handle = authenticated_handle

    def get_capabilities(self) -> ConnectorCapabilities:
        return ConnectorCapabilities(
            slug=self.slug,
            display_name=f"{self.slug.title()} (Simulated)",
            priority_order=self.priority_order,
            operations={
                "profile_lookup": CapabilitySupport.SIMULATED,
                "own_post_discovery": CapabilitySupport.SIMULATED,
                "own_post_deletion": (
                    CapabilitySupport.SIMULATED
                    if self._support_delete
                    else CapabilitySupport.GUIDED_USER_ACTION
                ),
            },
            notes="Explicit simulation mode for evaluation and development testing.",
        )

    async def check_public_accessibility(self, source_url: str) -> dict[str, Any]:
        is_deleted = any(item_id in source_url for item_id in self._deleted_ids)
        return {
            "url": source_url,
            "http_status": 404 if is_deleted else 200,
            "accessible": not is_deleted,
            "simulated": True,
        }

    async def search_profile(
        self,
        *,
        username: str | None = None,
        profile_url: str | None = None,
        user_id: UUID | None = None,
    ) -> list[DiscoveredItem]:
        results: list[DiscoveredItem] = []
        for item in self._items:
            if item.content_type == ContentType.PROFILE and (
                (username and item.author_handle == username)
                or (profile_url and item.source_url == profile_url)
            ):
                results.append(item)
        return results

    async def discover_content(
        self,
        *,
        user_id: UUID,
        max_items: int = 50,
    ) -> list[DiscoveredItem]:
        handle = self._authenticated_handle or next(
            (i.author_handle for i in self._items if i.content_type == ContentType.PROFILE and i.author_handle),
            None,
        )
        return [
            item.model_copy(
                update={
                    "metadata": {
                        **item.metadata,
                        "from_authenticated_feed": True,
                        "authenticated_session_handle": handle,
                    }
                }
            )
            for item in self._items
            if item.content_type != ContentType.PROFILE
        ][:max_items]

    async def delete_content(
        self,
        *,
        user_id: UUID,
        external_item_id: str,
        source_url: str,
    ) -> DeletionAttemptResult:
        logger.info("LEGACY_STEPS item_id=%s", external_item_id)
        if not self._support_delete:
            return DeletionAttemptResult(
                success=False,
                requires_user_action=True,
                status_note="Simulated guided deletion required.",
            )
        self._deleted_ids.add(external_item_id)
        return DeletionAttemptResult(
            success=True,
            external_request_id=f"sim-del-{external_item_id}",
            status_note="Simulated 3-step UI deletion confirmed.",
        )

    async def verify_item_removal(
        self,
        *,
        external_item_id: str | None,
        source_url: str,
        user_id: UUID | None = None,
    ) -> VerificationProbeResult:
        if external_item_id and external_item_id in self._deleted_ids:
            return VerificationProbeResult(
                outcome=VerificationOutcome.CONFIRMED_REMOVED,
                http_status=404,
                api_confirmed_absent=True,
                notes=(
                    "Simulation sandbox dry-run: mock item marked absent in demo fixture "
                    "(not verified on a live platform)."
                ),
            )
        return VerificationProbeResult(
            outcome=VerificationOutcome.STILL_PUBLICLY_AVAILABLE,
            http_status=200,
            api_confirmed_absent=False,
            notes="Simulated content still present.",
        )

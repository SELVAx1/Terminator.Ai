"""Social media connector registry ordered strictly by platform priority."""

from backend.integrations.social_media.base import SocialConnector
from backend.schemas.domain import PlatformSlug

PLATFORM_PRIORITY_ORDER: tuple[PlatformSlug, ...] = (
    PlatformSlug.TWITTER,
    PlatformSlug.INSTAGRAM,
    PlatformSlug.FACEBOOK,
    PlatformSlug.REDDIT,
)


class SocialConnectorRegistry:
    """Central registry for social media connectors."""

    def __init__(self) -> None:
        self._connectors: dict[PlatformSlug, SocialConnector] = {}

    def register(self, connector: SocialConnector) -> None:
        self._connectors[connector.platform_slug] = connector

    def get(self, slug: PlatformSlug) -> SocialConnector | None:
        return self._connectors.get(slug)

    def list_ordered(self) -> list[SocialConnector]:
        ordered: list[SocialConnector] = []
        for slug in PLATFORM_PRIORITY_ORDER:
            if slug in self._connectors:
                ordered.append(self._connectors[slug])
        return ordered

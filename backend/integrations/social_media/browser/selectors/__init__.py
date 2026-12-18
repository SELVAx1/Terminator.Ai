"""Declarative selector registry for supported social media platforms."""

from backend.integrations.social_media.browser.selectors.base import PlatformSelectorConfig
from backend.integrations.social_media.browser.selectors.facebook import FACEBOOK_SELECTORS
from backend.integrations.social_media.browser.selectors.instagram import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.selectors.reddit import REDDIT_SELECTORS
from backend.integrations.social_media.browser.selectors.twitter import TWITTER_SELECTORS
from backend.schemas.domain import PlatformSlug

PLATFORM_SELECTORS: dict[PlatformSlug, PlatformSelectorConfig] = {
    PlatformSlug.TWITTER: TWITTER_SELECTORS,
    PlatformSlug.INSTAGRAM: INSTAGRAM_SELECTORS,
    PlatformSlug.FACEBOOK: FACEBOOK_SELECTORS,
    PlatformSlug.REDDIT: REDDIT_SELECTORS,
}

__all__ = [
    "FACEBOOK_SELECTORS",
    "INSTAGRAM_SELECTORS",
    "PLATFORM_SELECTORS",
    "REDDIT_SELECTORS",
    "TWITTER_SELECTORS",
    "PlatformSelectorConfig",
]

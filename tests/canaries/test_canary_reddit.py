"""Per-platform canary tests for Reddit selector configuration (Milestone 3)."""

import httpx
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import REDDIT_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import LoginOutcome, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from tests.canaries.test_canary_twitter import _CanaryPage


async def test_canary_reddit_selector_config():
    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    conn = BrowserSessionConnector(
        selectors=REDDIT_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=enc),
        session_manager=SessionManager(repo=repo),
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
    )
    assert conn.platform_slug == PlatformSlug.REDDIT
    assert (await conn.classify_page_state(_CanaryPage({REDDIT_SELECTORS.authenticated_indicator}, "https://www.reddit.com/"))).outcome == LoginOutcome.LOGGED_IN
    assert (await conn.classify_page_state(_CanaryPage({'input[name="otp"]'}, "https://www.reddit.com/login/"))).outcome == LoginOutcome.NEEDS_USER
    assert (await conn.classify_page_state(_CanaryPage({'text="you are doing that too much"'}, "https://www.reddit.com/"))).outcome == LoginOutcome.BLOCKED_BY_PLATFORM

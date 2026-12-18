"""Per-platform canary tests for Instagram browser-session connector (Milestone 2)."""

import httpx
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import LoginOutcome, VerificationOutcome
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from tests.canaries.test_canary_twitter import _CanaryPage


async def test_canary_instagram_selectors_and_login_wall_verification():
    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    conn = BrowserSessionConnector(
        selectors=INSTAGRAM_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=enc),
        session_manager=SessionManager(repo=repo),
        public_transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"location": "https://www.instagram.com/accounts/login/"})
        ),
    )

    assert (await conn.classify_page_state(_CanaryPage({INSTAGRAM_SELECTORS.authenticated_indicator}, "https://www.instagram.com/"))).outcome == LoginOutcome.LOGGED_IN
    assert (await conn.classify_page_state(_CanaryPage({'input[name="verificationCode"]'}, "https://www.instagram.com/accounts/login/two_factor"))).outcome == LoginOutcome.NEEDS_USER
    assert (await conn.classify_page_state(_CanaryPage({'text="Action Blocked"'}, "https://www.instagram.com/"))).outcome == LoginOutcome.BLOCKED_BY_PLATFORM

    # Login wall redirect must return INCONCLUSIVE, never CONFIRMED_REMOVED
    probe = await conn.verify_item_removal(
        external_item_id="ig-1", source_url="https://www.instagram.com/p/ig-1/"
    )
    assert probe.outcome == VerificationOutcome.INCONCLUSIVE

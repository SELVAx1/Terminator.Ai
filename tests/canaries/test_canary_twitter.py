"""Per-platform canary tests for Twitter (X) browser-session connector (Milestone 1)."""

from uuid import uuid4

import httpx
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import TWITTER_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import LoginOutcome, VerificationOutcome
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider


class _CanaryPage:
    def __init__(self, active_selectors: set[str], url: str) -> None:
        self.selectors = active_selectors
        self.url = url

    async def goto(self, url: str) -> None:
        self.url = url

    async def has_selector(self, selector: str) -> bool:
        return selector in self.selectors

    async def fill_input(self, selector: str, value: str) -> None:
        pass

    async def click(self, selector: str) -> None:
        pass

    async def wait_for_selector(self, selector: str) -> bool:
        return selector in self.selectors


async def test_canary_twitter_selectors_and_classification():
    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    conn = BrowserSessionConnector(
        selectors=TWITTER_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=enc),
        session_manager=SessionManager(repo=repo),
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
    )

    assert (await conn.classify_page_state(_CanaryPage({TWITTER_SELECTORS.authenticated_indicator}, "https://x.com/home"))).outcome == LoginOutcome.LOGGED_IN
    assert (await conn.classify_page_state(_CanaryPage({'input[data-testid="ocfEnterTextTextInput"]'}, "https://x.com/i/flow/login"))).outcome == LoginOutcome.NEEDS_USER
    assert (await conn.classify_page_state(_CanaryPage({'text="Try again later"'}, "https://x.com/i/flow/login"))).outcome == LoginOutcome.BLOCKED_BY_PLATFORM

    # Bare 404 without authenticated view -> PUBLICLY_INACCESSIBLE
    probe = await conn.verify_item_removal(
        external_item_id="1", source_url="https://x.com/user/status/1", user_id=uuid4()
    )
    assert probe.outcome == VerificationOutcome.PUBLICLY_INACCESSIBLE

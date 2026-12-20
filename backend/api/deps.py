"""FastAPI dependencies wiring Vault CredentialProvider, SessionManager, and Browser Connectors."""

import tempfile
from functools import lru_cache
from pathlib import Path
from weakref import WeakKeyDictionary

from fastapi import Depends

from backend.config import Settings, get_settings
from backend.database.client import get_supabase_service_client
from backend.database.repositories import (
    InMemoryRepository,
    SupabaseRepository,
    TerminatorRepository,
)
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.playwright_page import create_playwright_page_factory
from backend.integrations.social_media.browser.selectors import PLATFORM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.rate_limiter import PlatformRateLimiter
from backend.security.vault import CredentialProvider
from backend.services.audit_service import AuditService
from backend.services.connect_session_service import ConnectSessionService
from backend.services.conversation_service import ConversationService
from backend.services.event_bus import CampaignEventBus
from backend.services.rag_service import RAGPolicyService
from backend.tools.gateway import ToolGateway


@lru_cache
def _get_in_memory_repo() -> InMemoryRepository:
    return InMemoryRepository()


@lru_cache
def get_rag_service() -> RAGPolicyService:
    return RAGPolicyService()


def get_repository(settings: Settings = Depends(get_settings)) -> TerminatorRepository:
    client = get_supabase_service_client(settings)
    if client is not None:
        return SupabaseRepository(client)
    return _get_in_memory_repo()


def get_rate_limiter(
    repo: TerminatorRepository = Depends(get_repository),
) -> PlatformRateLimiter:
    return PlatformRateLimiter(repo=repo)


def get_token_encryptor(settings: Settings = Depends(get_settings)) -> TokenEncryptor | None:
    if not settings.token_encryption_key or settings.token_encryption_key.startswith("REPLACE_WITH"):
        return None
    return TokenEncryptor(settings.token_encryption_key)


def get_credential_provider(
    repo: TerminatorRepository = Depends(get_repository),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
) -> CredentialProvider | None:
    if encryptor is None:
        return None
    return CredentialProvider(repo=repo, encryptor=encryptor)


def _display_hint_available() -> bool:
    """Cheap pre-check for interactive desktop availability (launch still try/excepts)."""
    import os

    if os.name == "nt":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


_MEMORY_SESSION_MANAGERS: WeakKeyDictionary[
    TerminatorRepository, dict[tuple[object, ...], SessionManager]
] = WeakKeyDictionary()
_SHARED_SESSION_MANAGERS: dict[tuple[object, ...], SessionManager] = {}


def _build_session_manager(
    *,
    repo: TerminatorRepository,
    profile_root: str,
    ttl_hours: int,
    max_session_actions: int,
    daily_cap: int,
    headless: bool,
    enable_live_browser: bool,
    token_encryption_key: str = "",
) -> SessionManager:
    # Persist live browser contexts & _live_pages across requests in both InMemory and Supabase modes.
    # In non-live/test environments without an explicit profile_root, keep persistent profiles inside temp
    # so automated tests never touch read-only OS AppData directories.
    effective_root = profile_root or (
        None
        if enable_live_browser
        else str(Path(tempfile.gettempdir()) / "terminator-test-profiles")
    )
    encryptor = None
    if token_encryption_key and not token_encryption_key.startswith("REPLACE_WITH"):
        encryptor = TokenEncryptor(token_encryption_key)
    return SessionManager(
        repo=repo,
        profile_root=effective_root,
        session_ttl_hours=ttl_hours,
        max_actions_per_session=max_session_actions,
        daily_cap_per_account=daily_cap,
        encryptor=encryptor,
        start_maintenance_timer=enable_live_browser,
        page_factory=(
            create_playwright_page_factory(headless=headless)
            if enable_live_browser
            else None
        ),
        visible_page_factory=(
            create_playwright_page_factory(headless=False)
            if enable_live_browser and not headless and _display_hint_available()
            else None
        ),
    )


def _clear_session_manager_caches() -> None:
    _MEMORY_SESSION_MANAGERS.clear()
    _SHARED_SESSION_MANAGERS.clear()


_build_session_manager.cache_clear = _clear_session_manager_caches  # type: ignore[attr-defined]


def get_session_manager(
    settings: Settings = Depends(get_settings),
    repo: TerminatorRepository = Depends(get_repository),
) -> SessionManager:
    config_key = (
        settings.browser_profile_root,
        settings.session_ttl_hours,
        settings.max_destructive_actions_per_session,
        settings.daily_action_cap_per_account,
        settings.browser_headless,
        settings.app_env != "test",
        settings.token_encryption_key,
    )
    if type(repo) is InMemoryRepository:
        per_repo = _MEMORY_SESSION_MANAGERS.setdefault(repo, {})
        if config_key not in per_repo:
            per_repo[config_key] = _build_session_manager(
                repo=repo,
                profile_root=settings.browser_profile_root,
                ttl_hours=settings.session_ttl_hours,
                max_session_actions=settings.max_destructive_actions_per_session,
                daily_cap=settings.daily_action_cap_per_account,
                headless=settings.browser_headless,
                enable_live_browser=settings.app_env != "test",
                token_encryption_key=settings.token_encryption_key,
            )
        return per_repo[config_key]

    shared_key = ("shared", type(repo), *config_key)
    if shared_key not in _SHARED_SESSION_MANAGERS:
        _SHARED_SESSION_MANAGERS[shared_key] = _build_session_manager(
            repo=repo,
            profile_root=settings.browser_profile_root,
            ttl_hours=settings.session_ttl_hours,
            max_session_actions=settings.max_destructive_actions_per_session,
            daily_cap=settings.daily_action_cap_per_account,
            headless=settings.browser_headless,
            enable_live_browser=settings.app_env != "test",
            token_encryption_key=settings.token_encryption_key,
        )
    return _SHARED_SESSION_MANAGERS[shared_key]


def get_connector_registry(
    repo: TerminatorRepository = Depends(get_repository),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
    session_manager: SessionManager = Depends(get_session_manager),
) -> SocialConnectorRegistry:
    registry = SocialConnectorRegistry()
    if encryptor is not None:
        cred_provider = CredentialProvider(repo=repo, encryptor=encryptor)
        for slug in (
            PlatformSlug.TWITTER,
            PlatformSlug.INSTAGRAM,
            PlatformSlug.FACEBOOK,
            PlatformSlug.REDDIT,
        ):
            registry.register(
                BrowserSessionConnector(
                    selectors=PLATFORM_SELECTORS[slug],
                    credential_provider=cred_provider,
                    session_manager=session_manager,
                )
            )
    return registry


def get_audit_service(
    repo: TerminatorRepository = Depends(get_repository),
) -> AuditService:
    return AuditService(repo)


def get_tool_gateway(
    repo: TerminatorRepository = Depends(get_repository),
    connectors: SocialConnectorRegistry = Depends(get_connector_registry),
    rate_limiter: PlatformRateLimiter = Depends(get_rate_limiter),
    rag_service: RAGPolicyService = Depends(get_rag_service),
) -> ToolGateway:
    return ToolGateway(
        repo=repo,
        connectors=connectors,
        rate_limiter=rate_limiter,
        rag_service=rag_service,
    )


@lru_cache
def _cached_event_bus() -> CampaignEventBus:
    return CampaignEventBus()


def get_event_bus(
    repo: TerminatorRepository = Depends(get_repository),
) -> CampaignEventBus:
    bus = _cached_event_bus()
    bus._repo = repo
    return bus


get_event_bus.cache_clear = _cached_event_bus.cache_clear  # type: ignore[attr-defined]


@lru_cache
def _cached_connect_session_service() -> ConnectSessionService:
    return ConnectSessionService()


def get_connect_session_service(
    repo: TerminatorRepository = Depends(get_repository),
    settings: Settings = Depends(get_settings),
) -> ConnectSessionService:
    svc = _cached_connect_session_service()
    if isinstance(settings, Settings) and isinstance(repo, TerminatorRepository) and settings.app_env != "test":
        svc.start_reaper(repo)
    return svc


get_connect_session_service.cache_clear = _cached_connect_session_service.cache_clear  # type: ignore[attr-defined]


def get_conversation_service(
    repo: TerminatorRepository = Depends(get_repository),
    gateway: ToolGateway = Depends(get_tool_gateway),
    event_bus: CampaignEventBus = Depends(get_event_bus),
    settings: Settings = Depends(get_settings),
    encryptor: TokenEncryptor | None = Depends(get_token_encryptor),
) -> ConversationService:
    return ConversationService(
        repo=repo,
        gateway=gateway,
        event_bus=event_bus,
        settings=settings,
        encryptor=encryptor,
    )

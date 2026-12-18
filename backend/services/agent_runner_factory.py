"""Factory selecting GoogleADKRunner or AzureFoundryRunner via AGENT_FRAMEWORK."""

from agents.azure_foundry.agent import AzureFoundryRunner
from agents.google_adk.agent import GoogleADKRunner
from agents.shared.contracts.runner import AgentRunner
from backend.config import Settings, get_settings
from backend.database.repositories import InMemoryRepository, TerminatorRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.playwright_page import create_playwright_page_factory
from backend.integrations.social_media.browser.selectors import PLATFORM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import AgentFramework, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from backend.tools.gateway import ToolGateway


def _build_default_gateway(
    cfg: Settings, repo: TerminatorRepository
) -> ToolGateway:
    registry = SocialConnectorRegistry()
    if cfg.token_encryption_key and not cfg.token_encryption_key.startswith("REPLACE_WITH"):
        cred_provider = CredentialProvider(
            repo=repo, encryptor=TokenEncryptor(cfg.token_encryption_key)
        )
        session_mgr = SessionManager(
            repo=repo,
            profile_root=cfg.browser_profile_root or None,
            session_ttl_hours=cfg.session_ttl_hours,
            max_actions_per_session=cfg.max_destructive_actions_per_session,
            daily_cap_per_account=cfg.daily_action_cap_per_account,
            page_factory=create_playwright_page_factory(headless=cfg.browser_headless),
        )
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
                    session_manager=session_mgr,
                )
            )
    return ToolGateway(repo=repo, connectors=registry)


def get_agent_runner(
    settings: Settings | None = None,
    *,
    repo: TerminatorRepository | None = None,
    gateway: ToolGateway | None = None,
) -> AgentRunner:
    cfg = settings or get_settings()
    active_repo = repo or InMemoryRepository()
    active_gateway = gateway or _build_default_gateway(cfg, active_repo)
    framework = AgentFramework(cfg.agent_framework)
    if framework == AgentFramework.GOOGLE_ADK:
        return GoogleADKRunner(
            repo=active_repo, gateway=active_gateway, model_name=cfg.adk_default_model
        )
    if framework == AgentFramework.AZURE_FOUNDRY:
        return AzureFoundryRunner(
            repo=active_repo,
            gateway=active_gateway,
            deployment_name=cfg.azure_foundry_model_deployment,
        )
    raise ValueError(f"Unsupported AGENT_FRAMEWORK: {cfg.agent_framework}")

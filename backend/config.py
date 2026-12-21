"""Application configuration loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed runtime settings for Terminator."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    agent_framework: Literal["google_adk", "azure_foundry"] = "google_adk"
    app_env: Literal["development", "staging", "production", "test"] = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    cors_origins: str = "http://localhost:5173"
    # Comma-separated chrome-extension://<id> origins permitted for /import-from-extension (credentials off).
    extension_cors_origins: str = ""

    # Security & Vault Encryption
    token_encryption_key: str = ""
    supabase_url: str = ""
    supabase_anon_key: str = ""
    supabase_service_role_key: str = ""
    supabase_jwt_secret: str = ""

    # Browser Session & Documented Rate-Limit Controls
    browser_profile_root: str = ""
    session_ttl_hours: int = 24
    # Upper cap applied to real imported auth cookie expiry timestamps (in days).
    max_imported_session_days: int = 90
    # Configurable fallback TTL for persistent browser profile sessions when the session cookie
    # carries no usable expiry (must never fall back to 24 hours).
    persistent_session_fallback_days: int = 30
    connect_session_timeout_seconds: int = 300
    max_destructive_actions_per_session: int = 40
    daily_action_cap_per_account: int = 100
    # Fixed client-side rate limit between destructive mutations (not a timing heuristic).
    mutation_rate_limit_seconds: float = 30.0
    browser_headless: bool = True

    # Framework Configuration
    google_api_key: str = ""
    adk_default_model: str = "gemini-2.5-pro"
    azure_foundry_project_endpoint: str = ""
    azure_foundry_model_deployment: str = "gpt-4.1"

    # Deletion agent loop limits — size these together.
    # Rule: deletion_max_steps × (expected latency per model call in seconds)
    #       must be comfortably below deletion_max_wall_clock_seconds.
    # At ~20 s/call, 30 steps ≈ 600 s — the two defaults are intentionally matched.
    # Raise the wall clock proportionally whenever you raise the step cap.
    deletion_max_steps: int = 30
    deletion_max_wall_clock_seconds: float = 600.0

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def extension_cors_origin_list(self) -> list[str]:
        combined = [
            *(origin.strip() for origin in self.extension_cors_origins.split(",") if origin.strip()),
            *(
                origin
                for origin in self.cors_origin_list
                if origin.startswith("chrome-extension://")
            ),
        ]
        return list(dict.fromkeys(combined))


@lru_cache
def get_settings() -> Settings:
    return Settings()

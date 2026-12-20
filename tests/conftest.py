"""Pytest configuration isolating the test suite from any developer .env file."""

import pytest

from backend.config import Settings, get_settings

_TEST_ENV_DEFAULTS = {
    "APP_ENV": "test",
    "AGENT_FRAMEWORK": "google_adk",
    "SUPABASE_URL": "",
    "SUPABASE_ANON_KEY": "",
    "SUPABASE_SERVICE_ROLE_KEY": "",
    "SUPABASE_JWT_SECRET": "",
    "TOKEN_ENCRYPTION_KEY": "",
    "BROWSER_HEADLESS": "true",
    "BROWSER_PROFILE_ROOT": "",
    "EXTENSION_CORS_ORIGINS": "",
    "GOOGLE_API_KEY": "",
    "AZURE_FOUNDRY_PROJECT_ENDPOINT": "",
}


@pytest.fixture(autouse=True)
def _isolate_settings_from_dotenv(monkeypatch: pytest.MonkeyPatch):
    """Ensure tests never depend on (or accidentally read) a local .env file."""
    orig_env_file = Settings.model_config.get("env_file")
    Settings.model_config["env_file"] = None
    for key, value in _TEST_ENV_DEFAULTS.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        yield
    finally:
        Settings.model_config["env_file"] = orig_env_file
        get_settings.cache_clear()

"""Pytest configuration isolating the test suite from any developer .env file."""

import importlib
import sys

import pytest

from backend.config import Settings, get_settings

_REQUIRED_PACKAGES = ["playwright"]


def pytest_configure(config: pytest.Config) -> None:  # noqa: ARG001
    """Fail fast with one clear message if a required package is missing.

    Running pytest with the system Python instead of the venv turns every
    Playwright-dependent test into a ModuleNotFoundError, which looks like eight
    pre-existing failures and can mask real regressions.  Catching it here stops
    the session immediately with an actionable message.
    """
    missing = [pkg for pkg in _REQUIRED_PACKAGES if importlib.util.find_spec(pkg) is None]
    if missing:
        interpreter = sys.executable
        pytest.exit(
            reason=(
                f"\n\nERROR: required package(s) not found in this interpreter: {missing}\n"
                f"Interpreter: {interpreter}\n\n"
                "You are likely running pytest with the system Python instead of the project venv.\n"
                "Run tests via the project entry point:\n\n"
                "  .\\test.ps1 -q\n\n"
                "Or activate the venv first:\n"
                "  .venv\\Scripts\\Activate.ps1\n"
                "  python -m pytest -q\n"
            ),
            returncode=4,
        )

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

"""Supabase client factory for backend services."""

from functools import lru_cache

from backend.config import Settings, get_settings
from supabase import Client, create_client


@lru_cache
def _create_cached_client(url: str, key: str) -> Client:
    return create_client(url, key)


def get_supabase_service_client(settings: Settings | None = None) -> Client | None:
    """Create a backend-only Supabase client using service_role credentials.

    Returns None when Supabase credentials are not configured (e.g., offline unit tests).
    """
    cfg = settings or get_settings()
    if not cfg.supabase_url or not cfg.supabase_service_role_key:
        return None
    if cfg.supabase_url.startswith("https://your-project") or cfg.supabase_service_role_key.startswith("your-"):
        return None
    return _create_cached_client(cfg.supabase_url, cfg.supabase_service_role_key)

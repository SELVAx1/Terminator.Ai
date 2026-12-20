"""Tests for Defect 6: get_session_manager never mutates a cached SessionManager's _repo per request."""

from backend.api.deps import get_session_manager
from backend.config import Settings
from backend.database.repositories import InMemoryRepository


def test_get_session_manager_does_not_mutate_shared_repo_per_request():
    settings = Settings(app_env="test")
    repo_a = InMemoryRepository()
    repo_b = InMemoryRepository()

    mgr_a = get_session_manager(settings=settings, repo=repo_a)
    mgr_b = get_session_manager(settings=settings, repo=repo_b)

    assert mgr_a._repo is repo_a, "Shared SessionManager._repo was mutated by a second request!"
    assert mgr_b._repo is repo_b
    assert mgr_a is not mgr_b

    # Same repo identity still returns the cached SessionManager
    assert get_session_manager(settings=settings, repo=repo_a) is mgr_a

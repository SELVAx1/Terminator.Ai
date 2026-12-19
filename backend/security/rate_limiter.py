"""Sliding-window and Retry-After rate limiter backed by row-per-call DB storage when available."""

from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any


class RateLimitExceededError(RuntimeError):
    """Raised when a platform connector quota is temporarily exhausted."""

    def __init__(self, platform: str, retry_after_seconds: int) -> None:
        self.platform = platform
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Rate limit reached for {platform}. Retry after {retry_after_seconds}s."
        )


class PlatformRateLimiter:
    """Tracks per-(user, platform) request windows (row-per-call) and monotonic Retry-After cooldowns."""

    def __init__(
        self,
        default_max_calls: int = 30,
        window_seconds: int = 900,
        repo: Any | None = None,
    ) -> None:
        self._default_max_calls = default_max_calls
        self._window = timedelta(seconds=window_seconds)
        self._repo = repo
        self._lock = Lock()
        self._calls: dict[tuple[str, str], deque[datetime]] = defaultdict(deque)
        self._cooldown_until: dict[tuple[str, str], datetime] = {}

    def set_cooldown(self, user_id: str, platform: str, retry_after_seconds: int) -> None:
        candidate = datetime.now(UTC) + timedelta(seconds=max(1, retry_after_seconds))
        if self._repo is not None and hasattr(self._repo, "set_rate_limit_cooldown"):
            self._repo.set_rate_limit_cooldown(user_id, platform, candidate)
            return
        with self._lock:
            key = (user_id, platform)
            existing = self._cooldown_until.get(key)
            self._cooldown_until[key] = max(existing, candidate) if existing else candidate

    def prune(self, *, older_than: timedelta | None = None) -> int:
        cutoff = datetime.now(UTC) - (older_than or self._window)
        if self._repo is not None and hasattr(self._repo, "prune_rate_limit_calls"):
            return int(self._repo.prune_rate_limit_calls(before=cutoff))
        removed = 0
        with self._lock:
            for history in self._calls.values():
                while history and history[0] <= cutoff:
                    history.popleft()
                    removed += 1
        return removed

    def check_and_consume(
        self, user_id: str, platform: str, max_calls: int | None = None
    ) -> None:
        now = datetime.now(UTC)
        limit = max_calls if max_calls is not None else self._default_max_calls
        cutoff = now - self._window

        if self._repo is not None and hasattr(self._repo, "record_rate_limit_call"):
            cooldown = self._repo.get_rate_limit_cooldown(user_id, platform)
            if cooldown is not None and cooldown > now:
                remaining = int((cooldown - now).total_seconds()) + 1
                raise RateLimitExceededError(platform, remaining)
            with self._lock:
                count = self._repo.count_rate_limit_calls(user_id, platform, cutoff)
                if count >= limit:
                    raise RateLimitExceededError(platform, max(1, int(self._window.total_seconds())))
                self._repo.record_rate_limit_call(user_id, platform, now)
            return

        with self._lock:
            key = (user_id, platform)
            cooldown = self._cooldown_until.get(key)
            if cooldown and cooldown > now:
                remaining = int((cooldown - now).total_seconds()) + 1
                raise RateLimitExceededError(platform, remaining)

            history = self._calls[key]
            while history and history[0] <= cutoff:
                history.popleft()

            if len(history) >= limit:
                retry_after = int((history[0] + self._window - now).total_seconds()) + 1
                raise RateLimitExceededError(platform, max(1, retry_after))

            history.append(now)

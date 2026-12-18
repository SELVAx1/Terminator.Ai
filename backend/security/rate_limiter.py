"""In-memory sliding-window and Retry-After rate limiter for platform connectors."""

from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta


class RateLimitExceededError(RuntimeError):
    """Raised when a platform connector quota is temporarily exhausted."""

    def __init__(self, platform: str, retry_after_seconds: int) -> None:
        self.platform = platform
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Rate limit reached for {platform}. Retry after {retry_after_seconds}s."
        )


class PlatformRateLimiter:
    """Tracks per-(user, platform) request windows and explicit platform Retry-After cooldowns."""

    def __init__(self, default_max_calls: int = 30, window_seconds: int = 900) -> None:
        self._default_max_calls = default_max_calls
        self._window = timedelta(seconds=window_seconds)
        self._calls: dict[tuple[str, str], deque[datetime]] = defaultdict(deque)
        self._cooldown_until: dict[tuple[str, str], datetime] = {}

    def set_cooldown(self, user_id: str, platform: str, retry_after_seconds: int) -> None:
        self._cooldown_until[(user_id, platform)] = datetime.now(UTC) + timedelta(
            seconds=max(1, retry_after_seconds)
        )

    def check_and_consume(
        self, user_id: str, platform: str, max_calls: int | None = None
    ) -> None:
        now = datetime.now(UTC)
        key = (user_id, platform)

        cooldown = self._cooldown_until.get(key)
        if cooldown and cooldown > now:
            remaining = int((cooldown - now).total_seconds()) + 1
            raise RateLimitExceededError(platform, remaining)

        history = self._calls[key]
        cutoff = now - self._window
        while history and history[0] <= cutoff:
            history.popleft()

        limit = max_calls if max_calls is not None else self._default_max_calls
        if len(history) >= limit:
            retry_after = int((history[0] + self._window - now).total_seconds()) + 1
            raise RateLimitExceededError(platform, max(1, retry_after))

        history.append(now)

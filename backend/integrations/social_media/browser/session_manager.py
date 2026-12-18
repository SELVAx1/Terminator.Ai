"""Ephemeral tmpfs (0700) per-(user, platform) browser profile and challenge session manager."""

import contextlib
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

if os.name == "nt":  # pragma: no cover - platform branch
    import msvcrt
else:  # pragma: no cover - platform branch
    import fcntl

from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import BrowserSessionRead, PlatformSlug
from backend.security.sanitization import sanitize_challenge_url


class ProfileLockError(RuntimeError):
    """Raised when a persistent profile directory is already open in another browser."""


_LOCK_GUARD = threading.Lock()
_HELD_LOCK_PATHS: set[Path] = set()


class ProfileFileLock:
    """Cross-platform non-blocking per-profile file lock ensuring 1 browser per directory."""

    def __init__(self, profile_dir: Path) -> None:
        self.profile_dir = profile_dir
        self.lock_path = (profile_dir / ".terminator.lock").resolve()
        self._fd: int | None = None
        self._released = False
        self._acquire()

    def _acquire(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        with _LOCK_GUARD:
            if self.lock_path in _HELD_LOCK_PATHS:
                raise ProfileLockError(
                    f"Profile directory '{self.profile_dir}' is already locked by an active browser session."
                )
            flags = os.O_CREAT | os.O_RDWR
            fd = os.open(str(self.lock_path), flags, 0o600)
            try:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                raise ProfileLockError(
                    f"Profile directory '{self.profile_dir}' is already open in another browser: {exc}"
                ) from exc
            self._fd = fd
            _HELD_LOCK_PATHS.add(self.lock_path)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        with _LOCK_GUARD:
            if self._fd is not None:
                with contextlib.suppress(OSError):
                    if os.name == "nt":
                        os.lseek(self._fd, 0, os.SEEK_SET)
                        msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(self._fd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(self._fd)
                self._fd = None
            _HELD_LOCK_PATHS.discard(self.lock_path)
            with contextlib.suppress(OSError):
                if self.lock_path.exists():
                    self.lock_path.unlink()


def get_persistent_profile_path(
    user_id: UUID,
    platform: PlatformSlug,
    *,
    os_name: str | None = None,
    env: Mapping[str, str] | None = None,
    base_override: Path | None = None,
    create: bool = True,
) -> Path:
    """Return OS-specific persistent Chrome profile directory for (user_id, platform).

    - Windows: %LOCALAPPDATA%/Terminator/profiles/<user_id>/<platform>
    - POSIX:   ~/.local/share/Terminator/profiles/<user_id>/<platform>
    Creates the directory if missing when create=True.
    """
    if base_override is not None:
        path = base_override / str(user_id) / platform.value
    else:
        target_os = os_name or os.name
        environ = env if env is not None else os.environ
        if target_os == "nt":
            local_app = environ.get("LOCALAPPDATA")
            base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        else:
            xdg_data = environ.get("XDG_DATA_HOME")
            base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
        path = base / "Terminator" / "profiles" / str(user_id) / platform.value
    if create:
        path.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
    return path


class SessionBudgetExceededError(PermissionError):
    """Raised when the 40-action session cap or daily per-account cap is reached."""


class SessionBlockedError(PermissionError):
    """Raised when a platform account is in a BLOCKED cooldown window."""

    def __init__(
        self,
        *,
        platform: PlatformSlug,
        block_type: str,
        detected_at: datetime | None,
        cooldown_until: datetime,
        consecutive_blocks: int,
    ) -> None:
        self.platform = platform
        self.block_type = block_type
        self.detected_at = detected_at
        self.cooldown_until = cooldown_until
        self.consecutive_blocks = consecutive_blocks
        super().__init__(
            f"{platform.value} session is blocked ({block_type}) until "
            f"{cooldown_until.isoformat()}."
        )


COOLDOWN_LADDER_HOURS: tuple[int, ...] = (24, 72, 168)


class SessionManager:
    """Manages isolated 0700 tmpfs profile directories, cookie reuse, TTL, and challenge queues."""

    def __init__(
        self,
        *,
        repo: TerminatorRepository,
        profile_root: str | Path | None = None,
        session_ttl_hours: int = 24,
        max_actions_per_session: int = 40,
        daily_cap_per_account: int = 100,
        page_factory: Callable[[Path], Any] | None = None,
        visible_page_factory: Callable[[Path], Any] | None = None,
    ) -> None:
        self._repo = repo
        self._session_ttl = timedelta(hours=session_ttl_hours)
        self._max_actions_per_session = max_actions_per_session
        self._daily_cap = daily_cap_per_account
        self._page_factory = page_factory
        self._visible_page_factory = visible_page_factory
        self._live_pages: dict[tuple[UUID, PlatformSlug], Any] = {}
        self._live_locks: dict[tuple[UUID, PlatformSlug], ProfileFileLock] = {}
        self._live_profile_dirs: dict[tuple[UUID, PlatformSlug], Path] = {}
        self._live_dirs: set[str] = set()

        if profile_root:
            self._root = Path(profile_root)
            self._persistent_root: Path | None = self._root / "persistent"
        elif os.name != "nt" and Path("/dev/shm").exists():
            self._root = Path("/dev/shm/terminator-profiles")
            self._persistent_root = None
        else:
            self._root = Path(tempfile.gettempdir()) / "terminator-profiles"
            self._persistent_root = None

        self._root.mkdir(parents=True, exist_ok=True)
        self._chmod_0700(self._root)
        self.startup_sweep()

    @staticmethod
    def _chmod_0700(path: Path) -> None:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass

    @staticmethod
    def profile_dir_name(user_id: UUID, platform: PlatformSlug) -> str:
        return f"u_{user_id.hex}_p_{platform.value}"

    def profile_path(self, user_id: UUID, platform: PlatformSlug) -> Path:
        return self._root / self.profile_dir_name(user_id, platform)

    def startup_sweep(self) -> int:
        """Delete any orphaned ephemeral profile directories on tmpfs (preserves persistent root)."""
        removed = 0
        if not self._root.exists():
            return 0
        for child in self._root.iterdir():
            if (
                child.is_dir()
                and child.name not in self._live_dirs
                and (self._persistent_root is None or child != self._persistent_root)
            ):
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        return removed

    def persistent_profile_path(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        create: bool = True,
    ) -> Path:
        """Resolve dedicated persistent Chrome profile for (user_id, platform)."""
        return get_persistent_profile_path(
            user_id,
            platform,
            base_override=self._persistent_root,
            create=create,
        )

    def acquire_profile_lock(self, profile_dir: Path) -> ProfileFileLock:
        """Acquire non-blocking per-profile file lock or raise ProfileLockError."""
        return ProfileFileLock(profile_dir)

    def allocate_profile_dir(self, user_id: UUID, platform: PlatformSlug) -> Path:
        """Create isolated 0700 ephemeral profile directory for (user_id, platform)."""
        name = self.profile_dir_name(user_id, platform)
        path = self._root / name
        path.mkdir(parents=True, exist_ok=True)
        self._chmod_0700(path)
        self._live_dirs.add(name)
        return path

    def wipe_profile(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Destroy ephemeral profile directory and clear live session state."""
        name = self.profile_dir_name(user_id, platform)
        self._live_dirs.discard(name)
        live_page = self._live_pages.pop((user_id, platform), None)
        if live_page is not None and hasattr(live_page, "close_background"):
            live_page.close_background()
        live_lock = self._live_locks.pop((user_id, platform), None)
        if live_lock is not None:
            live_lock.release()
        path = self._root / name
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)

    def wipe_persistent_profile(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Close any live lock and wipe the persistent Chrome profile directory on explicit delete/expiry."""
        live_page = self._live_pages.pop((user_id, platform), None)
        if live_page is not None and hasattr(live_page, "close_background"):
            live_page.close_background()
        live_lock = self._live_locks.pop((user_id, platform), None)
        if live_lock is not None:
            live_lock.release()
        p_path = get_persistent_profile_path(
            user_id,
            platform,
            base_override=self._persistent_root,
            create=False,
        )
        if p_path.exists():
            shutil.rmtree(p_path, ignore_errors=True)
        # Prune empty user/persistent wrapper dirs when scoped under self._persistent_root
        if self._persistent_root is not None:
            with contextlib.suppress(OSError):
                if p_path.parent.exists() and not any(p_path.parent.iterdir()):
                    p_path.parent.rmdir()
                if self._persistent_root.exists() and not any(self._persistent_root.iterdir()):
                    self._persistent_root.rmdir()

    @contextmanager
    def ephemeral_profile(self, user_id: UUID, platform: PlatformSlug):
        """Ensure profile directory is wiped both on clean exit and on crash."""
        path = self.allocate_profile_dir(user_id, platform)
        try:
            yield path
        finally:
            self.wipe_profile(user_id, platform)

    def get_active_page(self, user_id: UUID, platform: PlatformSlug) -> Any | None:
        """Return an active live browser page while the credential_vault session is unexpired."""
        now = datetime.now(UTC)
        vault_row = self._repo.get_vault_status(user_id, platform)
        vault_expires = vault_row.session_expires_at if vault_row is not None else None
        if vault_expires is not None and vault_expires.tzinfo is None:
            vault_expires = vault_expires.replace(tzinfo=UTC)

        if vault_row is not None and vault_row.status == "active" and (
            vault_expires is None or vault_expires > now
        ):
            return self._live_pages.get((user_id, platform))

        sess = self._repo.get_browser_session(user_id, platform)
        sess_exp = sess.expires_at if sess is not None else None
        if sess_exp is not None and sess_exp.tzinfo is None:
            sess_exp = sess_exp.replace(tzinfo=UTC)
        is_expired = (
            (vault_row is not None and vault_expires is not None and vault_expires <= now)
            or (vault_row is None and sess_exp is not None and sess_exp <= now)
        )
        if is_expired:
            self.expire_session(user_id, platform, now=now)
            return None
        return self._live_pages.get((user_id, platform))

    def wipe_expired_sessions(
        self,
        user_id: UUID,
        platform: PlatformSlug | None = None,
        *,
        now: datetime | None = None,
    ) -> list[PlatformSlug]:
        """Wipe expired 0700 profile directories using credential_vault as expiry authority."""
        check_time = now or datetime.now(UTC)
        expired_platforms: list[PlatformSlug] = []
        sessions = self._repo.list_browser_sessions(user_id)
        candidates = (
            [s for s in sessions if s.platform_slug == platform]
            if platform is not None
            else list(sessions)
        )
        checked: set[PlatformSlug] = set()
        for sess in candidates:
            if sess.platform_slug is None:
                continue
            checked.add(sess.platform_slug)
            vault_row = self._repo.get_vault_status(user_id, sess.platform_slug)
            vault_expires = vault_row.session_expires_at if vault_row is not None else None
            if vault_expires is not None and vault_expires.tzinfo is None:
                vault_expires = vault_expires.replace(tzinfo=UTC)
            # Credential vault is authoritative: active & unexpired vault rows never expire via browser_sessions
            if vault_row is not None and vault_row.status == "active" and (
                vault_expires is None or vault_expires > check_time
            ):
                continue
            sess_exp = sess.expires_at.replace(tzinfo=UTC) if sess.expires_at.tzinfo is None else sess.expires_at
            vault_expired = vault_row is not None and vault_expires is not None and vault_expires <= check_time
            orphan_expired = vault_row is None and sess_exp <= check_time
            if sess.session_status in ("active", "needs_user", "expired") and (
                vault_expired or orphan_expired
            ):
                self.expire_session(user_id, sess.platform_slug, now=check_time)
                expired_platforms.append(sess.platform_slug)
        if platform is not None and platform not in checked:
            vault_row = self._repo.get_vault_status(user_id, platform)
            vault_expires = vault_row.session_expires_at if vault_row is not None else None
            if vault_expires is not None and vault_expires.tzinfo is None:
                vault_expires = vault_expires.replace(tzinfo=UTC)
            if vault_row is not None and vault_expires is not None and vault_expires <= check_time:
                self.expire_session(user_id, platform, now=check_time)
                expired_platforms.append(platform)
        return expired_platforms

    def assert_not_blocked(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        now: datetime | None = None,
    ) -> None:
        """Pre-run guard: if account is BLOCKED and cooldown_until is in the future, raise."""
        check_time = now or datetime.now(UTC)
        sess = self._repo.get_browser_session(user_id, platform)
        if (
            sess is not None
            and sess.session_status == "blocked"
            and sess.cooldown_until is not None
            and sess.cooldown_until > check_time
        ):
            raise SessionBlockedError(
                platform=platform,
                block_type=sess.block_type or "platform_block",
                detected_at=sess.detected_at,
                cooldown_until=sess.cooldown_until,
                consecutive_blocks=sess.consecutive_blocks,
            )

    def close_live_page(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Close live browser page and release its file lock without deleting persistent profile."""
        self._live_profile_dirs.pop((user_id, platform), None)
        live_page = self._live_pages.pop((user_id, platform), None)
        if live_page is not None and hasattr(live_page, "close_background"):
            live_page.close_background()
        live_lock = self._live_locks.pop((user_id, platform), None)
        if live_lock is not None:
            live_lock.release()

    def open_or_reuse_page(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        profile_dir: Path | None = None,
    ) -> Any:
        """Return existing live page or launch browser on persistent/ephemeral profile under lock."""
        existing = self.get_active_page(user_id, platform)
        if existing is not None:
            if profile_dir is not None:
                tracked_dir = self._live_profile_dirs.get(
                    (user_id, platform),
                    getattr(existing, "_profile_dir", None),
                )
                if tracked_dir is not None and Path(tracked_dir) != profile_dir:
                    self.close_live_page(user_id, platform)
                    existing = None
            if existing is not None:
                return existing

        target_dir = profile_dir or self.allocate_profile_dir(user_id, platform)
        target_dir.mkdir(parents=True, exist_ok=True)
        self._chmod_0700(target_dir)
        if self._page_factory is None:
            raise RuntimeError("No browser page_factory configured for live browser execution.")
        lock = self.acquire_profile_lock(target_dir)
        try:
            page = self._page_factory(target_dir)
        except Exception:
            lock.release()
            raise
        self._live_locks[(user_id, platform)] = lock
        self._live_profile_dirs[(user_id, platform)] = target_dir
        self._live_pages[(user_id, platform)] = page
        return page

    def get_visible_page_factory(self) -> Callable[[Path], Any] | None:
        """Return visible browser factory for interactive connect-session flows."""
        return self._visible_page_factory or self._page_factory

    def mark_active(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        expires_at: datetime | None = None,
        profile_dir_name: str | None = None,
    ) -> BrowserSessionRead:
        now = datetime.now(UTC)
        existing = self._repo.get_browser_session(user_id, platform)
        target_expiry = expires_at or (now + self._session_ttl)
        dir_name = profile_dir_name or (
            existing.profile_dir_name
            if existing and existing.profile_dir_name
            else self.profile_dir_name(user_id, platform)
        )
        return self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=dir_name,
            session_status="active",
            expires_at=target_expiry,
            challenge_reason=None,
            challenge_url=None,
            last_authenticated_at=now,
            detected_at=existing.detected_at if existing else None,
            block_type=existing.block_type if existing else None,
            cooldown_until=existing.cooldown_until if existing else None,
            consecutive_blocks=existing.consecutive_blocks if existing else 0,
        )

    def mark_logged_in(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        expires_at: datetime | None = None,
    ) -> BrowserSessionRead:
        """Mark session active after verified authentication."""
        return self.mark_active(user_id, platform, expires_at=expires_at)

    def mark_clean_run_completed(self, user_id: UUID, platform: PlatformSlug) -> BrowserSessionRead:
        """Reset consecutive_blocks only after a completed post-cooldown run with zero blocks."""
        sess = self._repo.get_browser_session(user_id, platform)
        return self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status="active",
            expires_at=sess.expires_at if sess else datetime.now(UTC) + self._session_ttl,
            challenge_reason=None,
            challenge_url=None,
            last_authenticated_at=datetime.now(UTC),
            detected_at=None,
            block_type=None,
            cooldown_until=None,
            consecutive_blocks=0,
        )

    def mark_needs_user(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        reason: str,
        url: str,
    ) -> BrowserSessionRead:
        clean_url = sanitize_challenge_url(url)
        existing = self._repo.get_browser_session(user_id, platform)
        sess = self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status="needs_user",
            expires_at=existing.expires_at if existing else datetime.now(UTC) + self._session_ttl,
            challenge_reason=reason,
            challenge_url=clean_url,
            detected_at=existing.detected_at if existing else None,
            block_type=existing.block_type if existing else None,
            cooldown_until=existing.cooldown_until if existing else None,
            consecutive_blocks=existing.consecutive_blocks if existing else 0,
        )
        self._repo.record_audit_log(
            user_id=user_id,
            actor_type="session_manager",
            action="session.challenge_detected",
            resource_type="browser_session",
            resource_id=sess.id,
            decision="aborted",
            reason=f"NEEDS_USER ({reason})",
            metadata={"platform": platform.value, "challenge_url": clean_url},
        )
        return sess

    def mark_blocked(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        reason: str,
        block_type: str = "platform_block",
        now: datetime | None = None,
    ) -> BrowserSessionRead:
        """Transition session to BLOCKED with 24h -> 72h -> 7d escalating cooldown + immutable audit."""
        detected = now or datetime.now(UTC)
        existing = self._repo.get_browser_session(user_id, platform)
        next_consecutive = (existing.consecutive_blocks if existing else 0) + 1
        ladder_idx = min(next_consecutive - 1, len(COOLDOWN_LADDER_HOURS) - 1)
        cooldown_hours = COOLDOWN_LADDER_HOURS[ladder_idx]
        cooldown_until = detected + timedelta(hours=cooldown_hours)

        sess = self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status="blocked",
            expires_at=existing.expires_at if existing else detected + self._session_ttl,
            challenge_reason=reason,
            detected_at=detected,
            block_type=block_type,
            cooldown_until=cooldown_until,
            consecutive_blocks=next_consecutive,
        )
        self._repo.record_audit_log(
            user_id=user_id,
            actor_type="session_manager",
            action="session.blocked_by_platform",
            resource_type="browser_session",
            resource_id=sess.id,
            decision="halted",
            reason=f"{block_type}: {reason}",
            metadata={
                "platform": platform.value,
                "block_type": block_type,
                "detected_at": detected.isoformat(),
                "cooldown_until": cooldown_until.isoformat(),
                "cooldown_hours": cooldown_hours,
                "consecutive_blocks": next_consecutive,
            },
        )
        return sess

    async def submit_challenge_code(
        self,
        *,
        user_id: UUID,
        platform: PlatformSlug,
        code: str | None,
        challenge_input_selector: str | None = None,
        challenge_submit_selector: str | None = None,
    ) -> Any:
        """Type user-entered OTP/TOTP directly into the live page (never logged or sent to models)."""
        page = self._live_pages.get((user_id, platform))
        if page is None:
            raise LookupError("No live challenge browser session active.")
        if code and challenge_input_selector:
            try:
                await page.fill_input(challenge_input_selector, code)
                if challenge_submit_selector:
                    await page.click(challenge_submit_selector)
            finally:
                code = ""
                del code
        return page

    def check_and_consume_action_budget(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Enforce cooldown guard, max 40 destructive actions per session, and daily cap."""
        self.assert_not_blocked(user_id, platform)
        sess = self._repo.get_browser_session(user_id, platform)
        current_count = sess.actions_executed_count if sess else 0
        if current_count >= self._max_actions_per_session:
            raise SessionBudgetExceededError(
                f"Session destructive action cap ({self._max_actions_per_session}) reached."
            )
        self._repo.increment_vault_daily_actions(user_id, platform, self._daily_cap)
        self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status=sess.session_status if sess else "active",
            expires_at=sess.expires_at if sess else datetime.now(UTC) + self._session_ttl,
            actions_executed_count=current_count + 1,
            detected_at=sess.detected_at if sess else None,
            block_type=sess.block_type if sess else None,
            cooldown_until=sess.cooldown_until if sess else None,
            consecutive_blocks=sess.consecutive_blocks if sess else 0,
        )

    def expire_session(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        now: datetime | None = None,
    ) -> None:
        """Wipe 0700 profile directory and mark session expired while preserving cooldown metadata."""
        self.wipe_profile(user_id, platform)
        existing = self._repo.get_browser_session(user_id, platform)
        check_time = now or datetime.now(UTC)
        self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status="expired",
            expires_at=check_time,
            actions_executed_count=0,
            detected_at=existing.detected_at if existing else None,
            block_type=existing.block_type if existing else None,
            cooldown_until=existing.cooldown_until if existing else None,
            consecutive_blocks=existing.consecutive_blocks if existing else 0,
        )

    def destroy_session(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Destroy ephemeral and persistent profile directories and mark session destroyed."""
        self.wipe_profile(user_id, platform)
        self.wipe_persistent_profile(user_id, platform)
        self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status="destroyed",
            expires_at=datetime.now(UTC),
            actions_executed_count=0,
        )

    def release_all_locks(self) -> None:
        """Release any held per-profile locks (for clean shutdown/test teardown)."""
        for lock in list(self._live_locks.values()):
            with contextlib.suppress(OSError):
                lock.release()
        self._live_locks.clear()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.release_all_locks()

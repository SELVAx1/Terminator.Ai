"""Ephemeral tmpfs (0700) per-(user, platform) browser profile and challenge session manager."""

import contextlib
import logging
import os
import shutil
import tarfile
import tempfile
import threading
import zlib
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

if os.name == "nt":  # pragma: no cover - platform branch
    import msvcrt
else:  # pragma: no cover - platform branch
    import fcntl

from backend.database.repositories import TerminatorRepository
from backend.schemas.domain import BrowserSessionRead, PlatformSlug
from backend.security.encryption import TokenEncryptionError, TokenEncryptor
from backend.security.sanitization import sanitize_challenge_url

logger = logging.getLogger(__name__)

ORPHAN_SWEEP_MIN_AGE = timedelta(hours=24)

# Only archive session-carrying files (never cache/GPU/shader/service-worker bloat).
_SESSION_INCLUDE_REL_PATHS: tuple[str, ...] = (
    "Default/Network/Cookies",
    "Default/Network/Cookies-journal",
    "Default/Cookies",
    "Default/Cookies-journal",
    "Default/Local Storage",
    "Default/Session Storage",
    "Default/Preferences",
    "Default/Secure Preferences",
    "Local State",
)


class PersistentProfileDeleteTrigger(StrEnum):
    """The ONLY three lifecycle triggers permitted to delete a persistent profile."""

    USER_DISCONNECT = "user_disconnect"
    DETECTED_EXPIRY = "detected_expiry"
    STARTUP_SWEEP_ORPHAN = "startup_sweep_orphan"


class SessionReconnectRequiredError(RuntimeError):
    """Raised when an encrypted idle profile cannot be decrypted and must be reconnected."""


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
        encryptor: TokenEncryptor | None = None,
        instance_id: str | None = None,
        heartbeat_interval_seconds: float = 30.0,
        stale_session_seconds: int = 90,
        start_maintenance_timer: bool = False,
    ) -> None:
        self._repo = repo
        self._session_ttl = timedelta(hours=session_ttl_hours)
        self._max_actions_per_session = max_actions_per_session
        self._daily_cap = daily_cap_per_account
        self._page_factory = page_factory
        self._visible_page_factory = visible_page_factory
        self._encryptor = encryptor
        self._instance_id = instance_id or uuid4().hex
        self._heartbeat_interval = heartbeat_interval_seconds
        self._stale_session_seconds = stale_session_seconds
        self._stop_event = threading.Event()
        self._maintenance_thread: threading.Thread | None = None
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
        self.reconcile_stale_live_sessions(stale_after_seconds=self._stale_session_seconds)
        if start_maintenance_timer:
            self._start_maintenance_timer()

    def _start_maintenance_timer(self) -> None:
        if self._maintenance_thread is not None and self._maintenance_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.wait(self._heartbeat_interval):
                with contextlib.suppress(Exception):
                    self.touch_live_heartbeats()
                    self.reconcile_stale_live_sessions(
                        stale_after_seconds=self._stale_session_seconds
                    )

        self._maintenance_thread = threading.Thread(
            target=_loop, daemon=True, name=f"session-hb-{self._instance_id[:6]}"
        )
        self._maintenance_thread.start()

    def stop_background_tasks(self) -> None:
        """Stop the periodic heartbeat and stale-session reconcile thread cleanly."""
        self._stop_event.set()
        if self._maintenance_thread is not None:
            self._maintenance_thread.join(timeout=2.0)
            self._maintenance_thread = None

    def touch_live_heartbeats(self, *, now: datetime | None = None) -> int:
        """Refresh heartbeat_at for all live browser sessions owned by this instance."""
        ts = now or datetime.now(UTC)
        updated = 0
        for user_id, platform in list(self._live_pages.keys()):
            profile_dir = self._live_profile_dirs.get((user_id, platform))
            with contextlib.suppress(Exception):
                self._repo.upsert_live_session(
                    user_id=user_id,
                    platform_slug=platform,
                    instance_id=self._instance_id,
                    profile_dir=str(profile_dir or ""),
                    status="live",
                    heartbeat_at=ts,
                )
                updated += 1
        return updated

    def reconcile_stale_live_sessions(
        self, *, stale_after_seconds: int = 90, now: datetime | None = None
    ) -> int:
        """Reclaim only rows whose heartbeat_at is older than stale_after_seconds."""
        try:
            return int(
                self._repo.reconcile_stale_live_sessions(
                    stale_after_seconds=stale_after_seconds, now=now
                )
            )
        except Exception as exc:  # noqa: BLE001 - fail safe on transient DB lookup error
            logger.warning(
                "Skipping stale live_sessions reconcile (%s: %s).",
                type(exc).__name__,
                exc,
            )
            return 0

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

    def startup_sweep(self, *, now: datetime | None = None) -> int:
        """Delete orphaned ephemeral dirs, and fail-safely sweep unowned persistent profiles >24h old."""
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

        if self._persistent_root is None or not self._persistent_root.exists():
            return removed

        # Fail safe: if ownership lookup raises, skip the persistent sweep and delete nothing.
        try:
            owned_keys = self._repo.list_active_persistent_profile_keys()
        except Exception as exc:  # noqa: BLE001 - fail safe: keep all profiles if lookup fails
            logger.warning(
                "Skipping persistent profile startup sweep because ownership lookup failed (%s: %s).",
                type(exc).__name__,
                exc,
            )
            return removed

        check_time = (now or datetime.now(UTC)).timestamp()
        min_age_seconds = ORPHAN_SWEEP_MIN_AGE.total_seconds()
        for user_dir in list(self._persistent_root.iterdir()):
            if not user_dir.is_dir():
                continue
            user_id_str = user_dir.name
            for entry in list(user_dir.iterdir()):
                if entry.name.endswith(".enc"):
                    plat_str = entry.name[:-4]
                elif entry.is_dir():
                    plat_str = entry.name
                else:
                    continue
                if (user_id_str, plat_str) in owned_keys:
                    continue
                try:
                    age_seconds = check_time - entry.stat().st_mtime
                except OSError:
                    continue
                if age_seconds < min_age_seconds:
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    with contextlib.suppress(OSError):
                        entry.unlink()
                removed += 1
                logger.info(
                    "Deleted orphaned persistent profile user_id=%s platform=%s trigger=%s path=%s",
                    user_id_str,
                    plat_str,
                    PersistentProfileDeleteTrigger.STARTUP_SWEEP_ORPHAN.value,
                    entry,
                )
            with contextlib.suppress(OSError):
                if user_dir.exists() and not any(user_dir.iterdir()):
                    user_dir.rmdir()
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

    @staticmethod
    def _encrypted_archive_path(profile_dir: Path) -> Path:
        return profile_dir.with_name(f"{profile_dir.name}.enc")

    def _encrypt_persistent_profile_idle(
        self, user_id: UUID, platform: PlatformSlug, profile_dir: Path
    ) -> bool:
        """Encrypt session-carrying files between sessions; keep plaintext intact on any error.

        Note: cookies are encrypted between sessions. While Chromium runs, it writes
        its active profile to disk in plaintext.
        """
        if self._encryptor is None or not profile_dir.exists():
            return False

        enc_path = self._encrypted_archive_path(profile_dir)
        tmp_tar_path: Path | None = None
        tmp_enc_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=profile_dir.parent, prefix=".prof_tar_", suffix=".tgz", delete=False
            ) as tmp_tar:
                tmp_tar_path = Path(tmp_tar.name)
            archived_any = False
            with tarfile.open(tmp_tar_path, mode="w:gz") as tf:
                for rel in _SESSION_INCLUDE_REL_PATHS:
                    candidate = profile_dir / rel
                    if candidate.exists():
                        tf.add(candidate, arcname=rel, recursive=True)
                        archived_any = True
            if not archived_any:
                return False

            raw_bytes = tmp_tar_path.read_bytes()
            ciphertext = self._encryptor.encrypt_bytes(raw_bytes)

            with tempfile.NamedTemporaryFile(
                dir=profile_dir.parent, prefix=".prof_enc_", suffix=".tmp", delete=False
            ) as tmp_enc:
                tmp_enc_path = Path(tmp_enc.name)
                tmp_enc.write(ciphertext)
                tmp_enc.flush()
                os.fsync(tmp_enc.fileno())
            self._chmod_0700(tmp_enc_path)
            with contextlib.suppress(OSError):
                os.chmod(tmp_enc_path, 0o600)
            os.replace(tmp_enc_path, enc_path)
            tmp_enc_path = None
        except Exception as exc:  # noqa: BLE001 - keep plaintext intact on any archive/encrypt/IO failure
            logger.warning(
                "Failed to encrypt idle persistent profile user_id=%s platform=%s (%s: %s); keeping plaintext.",
                user_id,
                platform.value,
                type(exc).__name__,
                exc,
            )
            return False
        finally:
            if tmp_tar_path is not None:
                with contextlib.suppress(OSError):
                    tmp_tar_path.unlink(missing_ok=True)
            if tmp_enc_path is not None:
                with contextlib.suppress(OSError):
                    tmp_enc_path.unlink(missing_ok=True)

        # Only delete plaintext AFTER the .enc archive is durably fsynced and replaced on disk.
        shutil.rmtree(profile_dir, ignore_errors=True)
        return True

    def _restore_persistent_profile_if_encrypted(
        self, user_id: UUID, platform: PlatformSlug, profile_dir: Path
    ) -> None:
        """Restore encrypted idle profile archive into profile_dir; mark reconnect-needed on error."""
        enc_path = self._encrypted_archive_path(profile_dir)
        if profile_dir.exists() or not enc_path.exists():
            return
        if self._encryptor is None:
            return

        tmp_tar_path: Path | None = None
        try:
            plaintext = self._encryptor.decrypt_bytes(enc_path.read_bytes())
            with tempfile.NamedTemporaryFile(
                dir=enc_path.parent, prefix=".prof_dec_", suffix=".tgz", delete=False
            ) as tmp_tar:
                tmp_tar_path = Path(tmp_tar.name)
                tmp_tar.write(plaintext)
                tmp_tar.flush()

            profile_dir.mkdir(parents=True, exist_ok=True)
            self._chmod_0700(profile_dir)
            base_resolved = profile_dir.resolve()
            with tarfile.open(tmp_tar_path, mode="r:gz") as tf:
                for member in tf.getmembers():
                    member_path = (base_resolved / member.name).resolve()
                    if not str(member_path).startswith(str(base_resolved)):
                        raise tarfile.TarError("Unsafe archive member path rejected.")
                    tf.extract(member, path=base_resolved, filter="data")
        except (TokenEncryptionError, tarfile.TarError, OSError, EOFError, zlib.error) as exc:
            logger.warning(
                "Corrupt or undecryptable persistent profile archive user_id=%s platform=%s (%s); "
                "deleting archive and marking reconnect_required.",
                user_id,
                platform.value,
                type(exc).__name__,
            )
            shutil.rmtree(profile_dir, ignore_errors=True)
            with contextlib.suppress(OSError):
                enc_path.unlink(missing_ok=True)
            existing = self._repo.get_browser_session(user_id, platform)
            self._repo.upsert_browser_session(
                user_id=user_id,
                platform_slug=platform,
                profile_dir_name=self.profile_dir_name(user_id, platform),
                session_status="expired",
                expires_at=datetime.now(UTC),
                detected_at=existing.detected_at if existing else None,
                block_type=existing.block_type if existing else None,
                cooldown_until=existing.cooldown_until if existing else None,
                consecutive_blocks=existing.consecutive_blocks if existing else 0,
            )
            raise SessionReconnectRequiredError(
                f"Encrypted session for {platform.value} could not be decrypted. Please reconnect."
            ) from exc
        finally:
            if tmp_tar_path is not None:
                with contextlib.suppress(OSError):
                    tmp_tar_path.unlink(missing_ok=True)

    def encrypt_persistent_profile_idle(
        self, user_id: UUID, platform: PlatformSlug, profile_dir: Path
    ) -> bool:
        """Public wrapper to encrypt idle session files between sessions."""
        return self._encrypt_persistent_profile_idle(user_id, platform, profile_dir)

    def restore_persistent_profile_if_encrypted(
        self, user_id: UUID, platform: PlatformSlug, profile_dir: Path
    ) -> None:
        """Public wrapper to restore an idle-encrypted persistent profile before launch."""
        self._restore_persistent_profile_if_encrypted(user_id, platform, profile_dir)

    def wipe_persistent_profile(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        trigger: PersistentProfileDeleteTrigger,
    ) -> None:
        """Delete persistent profile & idle archive strictly for the 3 approved lifecycle triggers."""
        if not isinstance(trigger, PersistentProfileDeleteTrigger):
            raise ValueError(  # noqa: TRY004 - explicit contract check for approved trigger enum
                f"Invalid persistent profile deletion trigger {trigger!r}; "
                "must be one of user_disconnect, detected_expiry, or startup_sweep_orphan."
            )
        live_page = self._live_pages.pop((user_id, platform), None)
        if live_page is not None and hasattr(live_page, "close_background"):
            live_page.close_background()
        live_lock = self._live_locks.pop((user_id, platform), None)
        if live_lock is not None:
            live_lock.release()
        self._live_profile_dirs.pop((user_id, platform), None)
        p_path = get_persistent_profile_path(
            user_id,
            platform,
            base_override=self._persistent_root,
            create=False,
        )
        enc_path = self._encrypted_archive_path(p_path)
        if p_path.exists():
            shutil.rmtree(p_path, ignore_errors=True)
        if enc_path.exists():
            with contextlib.suppress(OSError):
                enc_path.unlink()
        logger.info(
            "Deleted persistent profile user_id=%s platform=%s trigger=%s path=%s",
            user_id,
            platform.value,
            trigger.value,
            p_path,
        )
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
        """Close live browser page and release its file lock without deleting or encrypting profile."""
        tracked_dir = self._live_profile_dirs.pop((user_id, platform), None)
        live_page = self._live_pages.pop((user_id, platform), None)
        if live_page is not None and hasattr(live_page, "close_background"):
            live_page.close_background()
        live_lock = self._live_locks.pop((user_id, platform), None)
        if live_lock is not None:
            live_lock.release()
        with contextlib.suppress(Exception):
            self._repo.upsert_live_session(
                user_id=user_id,
                platform_slug=platform,
                instance_id=self._instance_id,
                profile_dir=str(tracked_dir or ""),
                status="disconnected",
            )

    def close_session(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Close the active session and encrypt idle session cookies between sessions."""
        tracked_dir = self._live_profile_dirs.pop((user_id, platform), None)
        live_page = self._live_pages.pop((user_id, platform), None)
        if live_page is not None and hasattr(live_page, "close_background"):
            live_page.close_background()
        live_lock = self._live_locks.pop((user_id, platform), None)
        if live_lock is not None:
            live_lock.release()
        if tracked_dir is None:
            tracked_dir = get_persistent_profile_path(
                user_id,
                platform,
                base_override=self._persistent_root,
                create=False,
            )
        with contextlib.suppress(Exception):
            self._repo.upsert_live_session(
                user_id=user_id,
                platform_slug=platform,
                instance_id=self._instance_id,
                profile_dir=str(tracked_dir),
                status="disconnected",
            )
        ephemeral_dir = self.profile_path(user_id, platform)
        if tracked_dir != ephemeral_dir and tracked_dir.exists():
            self._encrypt_persistent_profile_idle(user_id, platform, tracked_dir)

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
        if profile_dir is not None:
            self._restore_persistent_profile_if_encrypted(user_id, platform, target_dir)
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
        with contextlib.suppress(Exception):
            self._repo.upsert_live_session(
                user_id=user_id,
                platform_slug=platform,
                instance_id=self._instance_id,
                profile_dir=str(target_dir),
                status="live",
            )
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
        vault_row = self._repo.get_vault_status(user_id, platform)
        if vault_row is not None and vault_row.profile_path:
            dir_ref = vault_row.profile_path
        elif sess is not None and sess.profile_dir_name:
            dir_ref = sess.profile_dir_name
        else:
            dir_ref = self.profile_dir_name(user_id, platform)
        return self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=dir_ref,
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

    def record_clean_run_if_needed(
        self,
        user_id: UUID,
        platform: PlatformSlug,
        *,
        now: datetime | None = None,
    ) -> BrowserSessionRead | None:
        """Reset block ladder from browser_sessions (single source of truth) if post-cooldown run succeeded."""
        check_time = now or datetime.now(UTC)
        sess = self._repo.get_browser_session(user_id, platform)
        if sess is None:
            return None
        if sess.consecutive_blocks <= 0 and sess.session_status != "blocked":
            return sess
        cooldown = sess.cooldown_until
        if cooldown is not None:
            cooldown_utc = cooldown.replace(tzinfo=UTC) if cooldown.tzinfo is None else cooldown
            if cooldown_utc > check_time:
                return sess
        return self.mark_clean_run_completed(user_id, platform)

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

    def assert_budget_available(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Pre-flight read-only check verifying cooldown and both budget caps without consuming."""
        self.assert_not_blocked(user_id, platform)
        effective_cap = min(self._max_actions_per_session, self._daily_cap)
        if self._repo.get_daily_action_count(user_id, platform) >= effective_cap:
            raise SessionBudgetExceededError(
                f"Daily destructive action cap ({effective_cap}) reached for {platform.value}."
            )
        vault_row = self._repo.get_vault_status(user_id, platform)
        if vault_row is not None and vault_row.daily_actions_count >= self._daily_cap:
            raise SessionBudgetExceededError(
                f"Vault daily action cap ({self._daily_cap}) reached for {platform.value}."
            )

    def check_and_consume_action_budget(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Enforce cooldown guard and BOTH vault and daily destructive action caps (no suppression)."""
        self.assert_not_blocked(user_id, platform)
        # Check & increment vault cap BEFORE consuming daily_action_counters so a vault-cap
        # rejection never leaves daily_action_counters permanently incremented.
        try:
            self._repo.increment_vault_daily_actions(user_id, platform, self._daily_cap)
        except PermissionError as exc:
            raise SessionBudgetExceededError(str(exc)) from exc
        effective_cap = min(self._max_actions_per_session, self._daily_cap)
        new_count = self._repo.increment_daily_action_count(user_id, platform, effective_cap)
        if new_count < 0:
            raise SessionBudgetExceededError(
                f"Daily destructive action cap ({effective_cap}) reached for {platform.value}."
            )
        sess = self._repo.get_browser_session(user_id, platform)
        self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status=sess.session_status if sess else "active",
            expires_at=sess.expires_at if sess else datetime.now(UTC) + self._session_ttl,
            actions_executed_count=new_count,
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
        """Wipe ephemeral & persistent profiles on detected expiry while preserving cooldown metadata."""
        self.wipe_profile(user_id, platform)
        self.wipe_persistent_profile(
            user_id,
            platform,
            trigger=PersistentProfileDeleteTrigger.DETECTED_EXPIRY,
        )
        existing = self._repo.get_browser_session(user_id, platform)
        check_time = now or datetime.now(UTC)
        self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status="expired",
            expires_at=check_time,
            detected_at=existing.detected_at if existing else None,
            block_type=existing.block_type if existing else None,
            cooldown_until=existing.cooldown_until if existing else None,
            consecutive_blocks=existing.consecutive_blocks if existing else 0,
        )

    def destroy_session(self, user_id: UUID, platform: PlatformSlug) -> None:
        """Destroy ephemeral and persistent profile directories and mark session destroyed."""
        self.wipe_profile(user_id, platform)
        self.wipe_persistent_profile(
            user_id,
            platform,
            trigger=PersistentProfileDeleteTrigger.USER_DISCONNECT,
        )
        self._repo.upsert_browser_session(
            user_id=user_id,
            platform_slug=platform,
            profile_dir_name=self.profile_dir_name(user_id, platform),
            session_status="destroyed",
            expires_at=datetime.now(UTC),
        )

    def release_all_locks(self) -> None:
        """Release any held per-profile locks (for clean shutdown/test teardown)."""
        for lock in list(self._live_locks.values()):
            with contextlib.suppress(OSError):
                lock.release()
        self._live_locks.clear()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.stop_background_tasks()
            self.release_all_locks()

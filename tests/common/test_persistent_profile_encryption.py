"""Tests for Item 3: idle persistent profile encryption, 3 lifecycle triggers, and fail-safe sweep."""

import logging
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import encode_persistent_profile_state


def _populate_profile(profile_dir: Path, cookie_secret: str = "super_secret_cookie_val_xyz") -> None:
    net_dir = profile_dir / "Default" / "Network"
    net_dir.mkdir(parents=True, exist_ok=True)
    (net_dir / "Cookies").write_bytes(cookie_secret.encode("utf-8"))
    ls_dir = profile_dir / "Default" / "Local Storage" / "leveldb"
    ls_dir.mkdir(parents=True, exist_ok=True)
    (ls_dir / "000001.log").write_text("localstorage-data", encoding="utf-8")
    (profile_dir / "Default" / "Preferences").write_text('{"profile": {}}', encoding="utf-8")
    (profile_dir / "Local State").write_text('{"os_crypt": {}}', encoding="utf-8")
    # Cache dir that MUST be skipped from archive
    cache_dir = profile_dir / "Default" / "Cache" / "Cache_Data"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "huge_blob.bin").write_bytes(b"X" * 2048)


class _DummyPage:
    def __init__(self, profile_dir: Path) -> None:
        self._profile_dir = profile_dir
        self.closed = False

    def close_background(self) -> None:
        self.closed = True


def _seed_active_vault(repo: InMemoryRepository, encryptor: TokenEncryptor, user_id, platform: PlatformSlug, pdir: Path):
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=platform,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )


def test_close_session_encrypts_session_files_only_and_reopen_restores(tmp_path: Path):
    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        encryptor=encryptor,
        page_factory=lambda p: _DummyPage(p),
    )
    user_id = uuid4()
    pdir = mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    _seed_active_vault(repo, encryptor, user_id, PlatformSlug.INSTAGRAM, pdir)
    _populate_profile(pdir, cookie_secret="ig_cookie_plaintext_secret_987")

    mgr.open_or_reuse_page(user_id, PlatformSlug.INSTAGRAM, profile_dir=pdir)
    mgr.close_session(user_id, PlatformSlug.INSTAGRAM)

    enc_path = pdir.with_name(f"{pdir.name}.enc")
    assert not pdir.exists()
    assert enc_path.exists()
    enc_bytes = enc_path.read_bytes()
    assert b"ig_cookie_plaintext_secret_987" not in enc_bytes

    # Reopen restores session files (and skips Cache_Data)
    mgr.open_or_reuse_page(user_id, PlatformSlug.INSTAGRAM, profile_dir=pdir)
    assert (pdir / "Default" / "Network" / "Cookies").read_bytes() == b"ig_cookie_plaintext_secret_987"
    assert (pdir / "Default" / "Preferences").exists()
    assert not (pdir / "Default" / "Cache" / "Cache_Data" / "huge_blob.bin").exists()
    mgr.release_all_locks()


def test_expire_session_deletes_persistent_profile_and_archive(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    from backend.integrations.social_media.browser.session_manager import (
        PersistentProfileDeleteTrigger,
    )

    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        encryptor=encryptor,
        page_factory=lambda p: _DummyPage(p),
    )
    user_id = uuid4()
    pdir = mgr.persistent_profile_path(user_id, PlatformSlug.TWITTER)
    _populate_profile(pdir)
    enc_path = pdir.with_name(f"{pdir.name}.enc")
    enc_path.write_bytes(b"fake-enc-archive")

    with caplog.at_level(logging.INFO):
        mgr.expire_session(user_id, PlatformSlug.TWITTER)

    assert not pdir.exists()
    assert not enc_path.exists()
    assert PersistentProfileDeleteTrigger.DETECTED_EXPIRY.value in caplog.text


def test_tampered_archive_marks_reconnect_needed_without_crash(tmp_path: Path):
    from backend.integrations.social_media.browser.session_manager import (
        SessionReconnectRequiredError,
    )

    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        encryptor=encryptor,
        page_factory=lambda p: _DummyPage(p),
    )
    user_id = uuid4()
    pdir = mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM, create=False)
    pdir.parent.mkdir(parents=True, exist_ok=True)
    _seed_active_vault(repo, encryptor, user_id, PlatformSlug.INSTAGRAM, pdir)
    enc_path = pdir.with_name(f"{pdir.name}.enc")
    enc_path.write_bytes(b"corrupted-tampered-ciphertext")

    with pytest.raises(SessionReconnectRequiredError):
        mgr.open_or_reuse_page(user_id, PlatformSlug.INSTAGRAM, profile_dir=pdir)

    assert not enc_path.exists()
    sess = repo.get_browser_session(user_id, PlatformSlug.INSTAGRAM)
    assert sess is not None and sess.session_status == "expired"


def test_encrypt_failure_keeps_plaintext_profile_intact(tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture):
    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    mgr = SessionManager(
        repo=repo,
        profile_root=tmp_path,
        encryptor=encryptor,
        page_factory=lambda p: _DummyPage(p),
    )
    user_id = uuid4()
    pdir = mgr.persistent_profile_path(user_id, PlatformSlug.TWITTER)
    _seed_active_vault(repo, encryptor, user_id, PlatformSlug.TWITTER, pdir)
    _populate_profile(pdir, cookie_secret="keep_me_safe")

    def _boom(_data: bytes) -> bytes:
        raise RuntimeError("disk full / encrypt boom")

    monkeypatch.setattr(encryptor, "encrypt_bytes", _boom)
    mgr.open_or_reuse_page(user_id, PlatformSlug.TWITTER, profile_dir=pdir)

    with caplog.at_level(logging.WARNING):
        mgr.close_session(user_id, PlatformSlug.TWITTER)

    assert (pdir / "Default" / "Network" / "Cookies").read_bytes() == b"keep_me_safe"
    assert not pdir.with_name(f"{pdir.name}.enc").exists()
    assert "keeping plaintext" in caplog.text.lower() or "encrypt" in caplog.text.lower()


def test_startup_sweep_error_deletes_nothing(tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture):
    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    user_id = uuid4()
    old_pdir = tmp_path / "persistent" / str(user_id) / "instagram"
    _populate_profile(old_pdir)
    old_ts = time.time() - 48 * 3600
    os.utime(old_pdir, (old_ts, old_ts))

    def _failing_lookup():
        raise RuntimeError("supabase connection dropped")

    monkeypatch.setattr(repo, "list_active_persistent_profile_keys", _failing_lookup)
    with caplog.at_level(logging.WARNING):
        mgr = SessionManager(repo=repo, profile_root=tmp_path, encryptor=encryptor)
    _ = mgr

    assert old_pdir.exists()
    assert "sweep" in caplog.text.lower()


def test_startup_sweep_only_deletes_unowned_older_than_24h(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    from backend.integrations.social_media.browser.session_manager import (
        PersistentProfileDeleteTrigger,
    )

    repo = InMemoryRepository()
    encryptor = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    old_ts = time.time() - 48 * 3600

    # 1. Unowned AND old -> MUST be deleted
    u_old = uuid4()
    p_old_orphan = tmp_path / "persistent" / str(u_old) / "instagram"
    _populate_profile(p_old_orphan)
    os.utime(p_old_orphan, (old_ts, old_ts))

    # 2. Unowned BUT fresh (<24h) -> MUST survive
    u_fresh = uuid4()
    p_fresh_orphan = tmp_path / "persistent" / str(u_fresh) / "twitter"
    _populate_profile(p_fresh_orphan)

    # 3. Owned AND old -> MUST survive
    u_owned = uuid4()
    p_owned = tmp_path / "persistent" / str(u_owned) / "reddit"
    _populate_profile(p_owned)
    os.utime(p_owned, (old_ts, old_ts))
    _seed_active_vault(repo, encryptor, u_owned, PlatformSlug.REDDIT, p_owned)

    with caplog.at_level(logging.INFO):
        SessionManager(repo=repo, profile_root=tmp_path, encryptor=encryptor)

    assert not p_old_orphan.exists()
    assert p_fresh_orphan.exists()
    assert p_owned.exists()
    assert str(u_old) in caplog.text
    assert "instagram" in caplog.text
    assert PersistentProfileDeleteTrigger.STARTUP_SWEEP_ORPHAN.value in caplog.text


def test_wipe_persistent_profile_rejects_invalid_trigger(tmp_path: Path):
    repo = InMemoryRepository()
    mgr = SessionManager(repo=repo, profile_root=tmp_path)
    user_id = uuid4()
    with pytest.raises(ValueError, match="trigger"):
        mgr.wipe_persistent_profile(user_id, PlatformSlug.TWITTER, trigger="scrape_failed")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_connect_flow_restores_encrypted_profile_and_encrypts_on_complete(tmp_path: Path):
    from backend.config import Settings
    from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
    from backend.integrations.social_media.registry import SocialConnectorRegistry
    from backend.services.audit_service import AuditService
    from backend.services.connect_session_service import ConnectSessionService
    from backend.services.event_bus import CampaignEventBus

    key = Fernet.generate_key().decode("utf-8")
    enc = TokenEncryptor(key)
    repo = InMemoryRepository()
    mgr = SessionManager(repo=repo, profile_root=tmp_path, encryptor=enc)
    user_id = uuid4()
    platform = PlatformSlug.INSTAGRAM
    pdir = mgr.persistent_profile_path(user_id, platform, create=True)
    _populate_profile(pdir)

    mgr.close_session(user_id, platform)
    assert not pdir.exists()
    assert mgr._encrypted_archive_path(pdir).exists()

    saw_restored_file_at_launch: list[bool] = []

    class _FakeConnectPage:
        url = INSTAGRAM_SELECTORS.login_url

        async def check_reachability(self, _url: str) -> bool:
            return True

        async def goto(self, url: str) -> None:
            self.url = url

        async def has_selector(self, _sel: str) -> bool:
            return False

        async def get_context_cookies(self) -> list[dict]:
            return [
                {
                    "name": "sessionid",
                    "value": "ig-sess-ok",
                    "domain": ".instagram.com",
                    "path": "/",
                    "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
                    "httpOnly": True,
                }
            ]

        async def close(self) -> None:
            return None

    def _visible_factory(launched_dir: Path):
        saw_restored_file_at_launch.append((launched_dir / "Default" / "Network" / "Cookies").is_file())
        return _FakeConnectPage()

    mgr._visible_page_factory = _visible_factory
    settings = Settings(
        app_env="test",
        supabase_url="",
        supabase_service_role_key="",
        token_encryption_key=key,
        browser_headless=False,
    )
    svc = ConnectSessionService()
    started = await svc.start_flow(
        user_id=user_id,
        platform=platform,
        consent_text_version="v1",
        campaign_id=None,
        settings=settings,
        session_manager=mgr,
    )
    assert saw_restored_file_at_launch == [True], "Encrypted profile was NOT restored before launch!"

    polled = await svc.poll_flow(
        user_id=user_id,
        platform=platform,
        flow_id=started.flow_id,
        settings=settings,
        repo=repo,
        encryptor=enc,
        session_manager=mgr,
        registry=SocialConnectorRegistry(),
        audit=AuditService(repo),
        bus=CampaignEventBus(),
    )
    assert polled.status == "completed"
    assert not pdir.exists()
    assert mgr._encrypted_archive_path(pdir).exists()

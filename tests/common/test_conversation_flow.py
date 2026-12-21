"""End-to-end API tests for the conversational campaign thread flow and security invariants."""

import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api.deps import (
    _get_in_memory_repo,
    get_connect_session_service,
    get_connector_registry,
    get_session_manager,
)
from backend.config import get_settings
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import (
    INSTAGRAM_SELECTORS,
    PLATFORM_SELECTORS,
    TWITTER_SELECTORS,
)
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.main import create_app
from backend.schemas.domain import ContentType, PlatformSlug
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider


def _make_auth_header(user_id, secret: str) -> dict[str, str]:
    token = jwt.encode(
        {
            "sub": str(user_id),
            "email": "privacy-tester@example.com",
            "role": "authenticated",
            "aud": "authenticated",
            "exp": datetime.now(UTC) + timedelta(minutes=15),
        },
        secret,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


class _ConversationalFakePage:
    """In-memory Playwright-compatible page supporting session hydration, OTP challenges, feed discovery, and delete."""

    def __init__(self, *, require_challenge: bool = False, fail_probe: bool = False) -> None:
        self.url = "about:blank"
        self.logged_in = False
        self.require_challenge = require_challenge
        self.fail_probe = fail_probe
        self.probe_done = False
        self.selectors: set[str] = set()
        self.deleted_urls: set[str] = set()
        self.filled: list[tuple[str, str]] = []
        self.hydrated_cookies: list[dict] = []
        self.captured_storage_state: dict = {"cookies": [], "origins": []}
        self.context_cookies: list[dict] = []
        self.closed = False
        self.reachability_ok = True
        self.browser_channel = "chrome"
        self.last_reachability_status: int | None = 204
        self.last_reachability_error: str | None = None
        self.visited_urls: list[str] = []
        self.authenticated_handle: str | None = None
        self.items: list[DiscoveredItem] = [
            DiscoveredItem(
                external_item_id="tw-conv-1",
                content_type=ContentType.POST,
                source_url="https://x.com/alex_privacy/status/999001",
                text_content="Old tweet sharing alex@example.com contact info @alex_privacy",
                author_id="u_alex",
                author_handle="alex_privacy",
            )
        ]

    async def get_authenticated_handle(self, selector: str = "") -> str | None:
        _ = selector
        return self.authenticated_handle

    async def hydrate_session(self, cookies: list[dict], origins: list[dict]) -> None:
        _ = origins
        self.hydrated_cookies = list(cookies)
        self.context_cookies = list(cookies)
        if not self.fail_probe and cookies:
            self.logged_in = True

    async def export_storage_state(self) -> dict:
        return dict(self.captured_storage_state)

    async def get_context_cookies(self) -> list[dict]:
        if self.context_cookies:
            return [dict(c) for c in self.context_cookies]
        return [dict(c) for c in self.captured_storage_state.get("cookies", [])]

    async def close(self) -> None:
        self.closed = True

    async def check_reachability(self, url: str = "https://www.google.com/generate_204") -> bool:
        self.visited_urls.append(url)
        if self.reachability_ok:
            self.last_reachability_status = 204
            self.last_reachability_error = None
            return True
        self.last_reachability_status = None
        self.last_reachability_error = "TimeoutError: Page.goto: Timeout 15000ms exceeded."
        return False

    async def goto(self, url: str) -> None:
        self.visited_urls.append(url)
        self.url = url
        self.selectors.clear()
        if url == TWITTER_SELECTORS.home_url and self.require_challenge and self.probe_done:
            self.logged_in = False
            self.url = "https://x.com/account/login_challenge?challenge_id=secret123"
            self.selectors.add(TWITTER_SELECTORS.challenge_code_input)
            self.selectors.add(TWITTER_SELECTORS.challenge_submit_button)
            return
        if url == TWITTER_SELECTORS.home_url and self.logged_in and not self.probe_done:
            self.probe_done = True
        if self.logged_in:
            self.selectors.add(TWITTER_SELECTORS.authenticated_indicator)
            self.selectors.add(INSTAGRAM_SELECTORS.authenticated_indicator)
            if "/status/" in url:
                if url in self.deleted_urls:
                    # Fresh navigation to a deleted post URL: platform shows tombstone.
                    self.selectors.add(TWITTER_SELECTORS.deletion_confirmed_indicator)
                else:
                    self.selectors.add(TWITTER_SELECTORS.feed_item_selector)
                    self.selectors.add(TWITTER_SELECTORS.menu_button)
        else:
            for lo in TWITTER_SELECTORS.logged_out_indicators:
                self.selectors.add(lo)

    async def has_selector(self, selector: str) -> bool:
        return selector in self.selectors

    async def fill_input(self, selector: str, value: str) -> None:
        self.filled.append((selector, value))

    async def click(self, selector: str) -> None:
        if selector == TWITTER_SELECTORS.submit_button:
            self.selectors.clear()
            if self.require_challenge:
                self.url = "https://x.com/account/login_challenge?challenge_id=secret123"
                self.selectors.add(TWITTER_SELECTORS.challenge_code_input)
                self.selectors.add(TWITTER_SELECTORS.challenge_submit_button)
            else:
                self.logged_in = True
                self.selectors.add(TWITTER_SELECTORS.authenticated_indicator)
        elif selector == TWITTER_SELECTORS.challenge_submit_button:
            self.require_challenge = False
            self.logged_in = True
            self.url = TWITTER_SELECTORS.home_url
            self.selectors.clear()
            self.selectors.add(TWITTER_SELECTORS.authenticated_indicator)
        elif selector in (TWITTER_SELECTORS.menu_button, TWITTER_SELECTORS.delete_menu_item):
            self.selectors.add(TWITTER_SELECTORS.confirm_delete_button)
        elif selector == TWITTER_SELECTORS.confirm_delete_button:
            self.deleted_urls.add(self.url)
            self.selectors.discard(TWITTER_SELECTORS.feed_item_selector)
            self.selectors.add(TWITTER_SELECTORS.deletion_confirmed_indicator)

    async def wait_for_selector(self, selector: str) -> bool:
        return selector in self.selectors

    async def extract_feed_items(self, max_items: int = 50) -> list[DiscoveredItem]:
        return self.items[:max_items]

    async def extract_profile_items(self, **_kwargs) -> list[DiscoveredItem]:
        return self.items

    async def observe_dom(self, **_kwargs) -> dict:
        if TWITTER_SELECTORS.confirm_delete_button in self.selectors:
            return {
                "url": self.url,
                "title": "Confirm delete",
                "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
                "elements": [
                    {
                        "role": "button",
                        "name": "Delete",
                        "clickable": True,
                        "in_dialog": True,
                        "selector": TWITTER_SELECTORS.confirm_delete_button,
                    }
                ],
            }
        return {
            "url": self.url,
            "title": "Post",
            "dialog": None,
            "elements": [
                {
                    "role": "button",
                    "name": "More options",
                    "clickable": True,
                    "selector": TWITTER_SELECTORS.menu_button,
                }
            ],
        }

    async def click_observed(self, _index: int, element=None) -> None:
        if element is not None and element.selector:
            await self.click(element.selector)


def _setup_test_app(
    monkeypatch,
    *,
    framework: str = "google_adk",
    require_challenge: bool = False,
    fail_probe: bool = False,
):
    secret = "test-jwt-secret-at-least-32-bytes-long"
    fernet_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", secret)
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", fernet_key)
    monkeypatch.setenv("AGENT_FRAMEWORK", framework)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("BROWSER_HEADLESS", "false")

    get_settings.cache_clear()
    _get_in_memory_repo.cache_clear()
    get_connect_session_service.cache_clear()

    repo = InMemoryRepository()
    monkeypatch.setattr("backend.api.deps._get_in_memory_repo", lambda: repo)

    tmp_dir = Path(tempfile.mkdtemp())
    fake_page = _ConversationalFakePage(
        require_challenge=require_challenge, fail_probe=fail_probe
    )
    session_mgr = SessionManager(
        repo=repo,
        profile_root=tmp_dir,
        page_factory=lambda _dir: fake_page,
    )
    encryptor = TokenEncryptor(fernet_key)
    cred_provider = CredentialProvider(repo=repo, encryptor=encryptor)

    def _transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in fake_page.deleted_urls:
            return httpx.Response(404, text="Post unavailable")
        return httpx.Response(200, text="Public post visible")

    async def _conv_nav_model(prompt: str) -> str:
        if "More options" in prompt:
            return json.dumps({"action": "click", "index": 1, "reason": "Open post menu"})
        if 'Dialog: "Delete post?"' in prompt:
            return json.dumps({"action": "request_commit", "index": 1, "reason": "Confirm delete"})
        return json.dumps({"action": "stop", "reason": "No delete button"})

    registry = SocialConnectorRegistry()
    for slug in (
        PlatformSlug.TWITTER,
        PlatformSlug.INSTAGRAM,
        PlatformSlug.FACEBOOK,
        PlatformSlug.REDDIT,
    ):
        registry.register(
            BrowserSessionConnector(
                selectors=PLATFORM_SELECTORS[slug],
                credential_provider=cred_provider,
                session_manager=session_mgr,
                public_transport=httpx.MockTransport(_transport),
                pause_func=lambda _s: _noop_async(),
                navigation_model_caller=_conv_nav_model,
            )
        )

    app = create_app()
    app.dependency_overrides[get_session_manager] = lambda: session_mgr
    app.dependency_overrides[get_connector_registry] = lambda: registry
    return app, secret, fake_page, tmp_dir


async def _noop_async() -> None:
    return None


def _wait_for_job(client: TestClient, headers: dict[str, str], job_id: str) -> dict:
    import time

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        resp = client.get(f"/api/v1/consents/jobs/{job_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in ("completed", "paused", "failed"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"Execution job {job_id} did not finish within 5s")


def test_conversational_thread_vault_approval_and_replay_protection(monkeypatch):
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    with TestClient(app) as client:
        _run_conversational_thread_vault_approval(client, secret, fake_page)


def _run_conversational_thread_vault_approval(client: TestClient, secret: str, fake_page):

    user_a = uuid4()
    user_b = uuid4()
    headers_a = _make_auth_header(user_a, secret)
    headers_b = _make_auth_header(user_b, secret)

    # Create primary identity so @alex_privacy is a confirmed match
    prof = client.post(
        "/api/v1/profiles",
        headers=headers_a,
        json={
            "profile_label": "Primary",
            "full_name": "Alex Privacy",
            "known_usernames": ["alex_privacy"],
            "emails": ["alex@example.com"],
        },
    )
    assert prof.status_code == 201

    # 1. Start a thread
    thread_resp = client.post(
        "/api/v1/campaigns/threads",
        headers=headers_a,
        json={
            "title": "X Cleanup",
            "target_platforms": ["twitter"],
            "is_simulation": False,
            "live_platforms": ["twitter"],
        },
    )
    assert thread_resp.status_code == 201
    campaign_id = thread_resp.json()["id"]

    # Tenant isolation: User B cannot read or post to User A's thread
    assert client.get(f"/api/v1/campaigns/{campaign_id}/messages", headers=headers_b).status_code == 404
    assert (
        client.post(
            f"/api/v1/campaigns/{campaign_id}/messages",
            headers=headers_b,
            json={"text": "Scan my X"},
        ).status_code
        == 404
    )

    # 2. Inline secret in chat is scrubbed & rejected safely
    secret_resp = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers_a,
        json={"text": "Here is my password: MySecretPassword123"},
    )
    assert secret_resp.status_code == 200
    all_msgs = client.get(f"/api/v1/campaigns/{campaign_id}/messages", headers=headers_a).json()
    assert "MySecretPassword123" not in json.dumps(all_msgs)
    assert any(
        m["message_type"] == "agent_question" and "Never type passwords" in m["payload"]["prompt"]
        for m in all_msgs
    )

    # 3. Asking to scan without a Vault login emits secure_entry_link
    need_vault = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers_a,
        json={"text": "Scan my Twitter (X) handle @alex_privacy"},
    )
    assert need_vault.status_code == 200
    types = [m["message_type"] for m in need_vault.json()]
    assert "secure_entry_link" in types

    # 4. Import browser session storageState through isolated endpoint (never passwords, never chat)
    valid_storage = {
        "cookies": [
            {"name": "auth_token", "value": "VaultOnlyCookieSecret!", "domain": ".x.com", "path": "/"},
            {"name": "ct0", "value": "VaultCsrfSecret!", "domain": ".x.com", "path": "/"},
            {"name": "twid", "value": "u=9001", "domain": ".x.com", "path": "/"},
        ],
        "origins": [],
    }
    vault_resp = client.post(
        f"/api/v1/accounts/vault/twitter/import-session?campaign_id={campaign_id}",
        headers=headers_a,
        json={
            "storage_state": valid_storage,
            "vault_consent_accepted": True,
        },
    )
    assert vault_resp.status_code == 201

    # 5. Re-run scan now that Vault login exists -> emits discovered_item_card & approval_card
    fake_page.authenticated_handle = "alex_privacy"
    scan_resp = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers_a,
        json={"text": "Scan @alex_privacy on twitter now"},
    )
    assert scan_resp.status_code == 200
    emitted = scan_resp.json()
    assert any(m["message_type"] == "discovered_item_card" for m in emitted)
    approval_msgs = [m for m in emitted if m["message_type"] == "approval_card"]
    assert len(approval_msgs) == 1
    approval_payload = approval_msgs[0]["payload"]
    confirm_token = approval_payload["confirm_token"]
    footprint_ids = [item["footprint_id"] for item in approval_payload["items"]]
    assert len(footprint_ids) == 1
    assert not fake_page.deleted_urls  # Nothing deleted before button approval!

    # 6. Tampered footprint list must fail 403 and keep token unconsumed
    tamper_resp = client.post(
        "/api/v1/consents/approve-card",
        headers=headers_a,
        json={
            "campaign_id": campaign_id,
            "confirm_token": confirm_token,
            "footprint_ids": [str(uuid4())],
        },
    )
    assert tamper_resp.status_code == 403

    # 7. Clicking ApprovalCard button enqueues async 3-step deletion + dual-view verification + result card
    approve_resp = client.post(
        "/api/v1/consents/approve-card",
        headers=headers_a,
        json={
            "campaign_id": campaign_id,
            "confirm_token": confirm_token,
            "footprint_ids": footprint_ids,
        },
    )
    assert approve_resp.status_code == 202
    job_id = approve_resp.json()["job_id"]
    job_body = _wait_for_job(client, headers_a, job_id)
    assert job_body["status"] == "completed"
    body = job_body["result_summary"]
    assert body["executed_count"] == 1
    assert body["aborted"] is False
    result_card = body["result_message"]
    assert result_card["message_type"] == "result"
    assert result_card["payload"]["counts"]["confirmed_removals"] == 1
    assert "VaultOnlyCookieSecret!" not in json.dumps(
        client.get(f"/api/v1/campaigns/{campaign_id}/messages", headers=headers_a).json()
    )

    # 8. Replay of the same one-shot confirm_token must fail 403
    replay_resp = client.post(
        "/api/v1/consents/approve-card",
        headers=headers_a,
        json={
            "campaign_id": campaign_id,
            "confirm_token": confirm_token,
            "footprint_ids": footprint_ids,
        },
    )
    assert replay_resp.status_code == 403


def test_conversational_challenge_card_and_azure_foundry_parity(monkeypatch):
    app, secret, _page, _tmp = _setup_test_app(
        monkeypatch, framework="azure_foundry", require_challenge=True
    )
    client = TestClient(app)

    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    thread_resp = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={
            "title": "Foundry Challenge Test",
            "target_platforms": ["twitter"],
            "is_simulation": False,
            "live_platforms": ["twitter"],
        },
    )
    assert thread_resp.status_code == 201
    assert thread_resp.json()["active_framework"] == "azure_foundry"
    campaign_id = thread_resp.json()["id"]

    # Import session state for live check (passes initial health probe, triggers challenge mid-scan)
    assert (
        client.post(
            f"/api/v1/accounts/vault/twitter/import-session?campaign_id={campaign_id}",
            headers=headers,
            json={
                "storage_state": {
                    "cookies": [
                        {"name": "auth_token", "value": "f_tok", "domain": ".x.com"},
                        {"name": "ct0", "value": "f_ct0", "domain": ".x.com"},
                        {"name": "twid", "value": "u=9002", "domain": ".x.com"},
                    ],
                    "origins": [],
                },
                "vault_consent_accepted": True,
            },
        ).status_code
        == 201
    )

    # Trigger scan -> login hits OTP checkpoint -> emits challenge_card with sanitized URL
    scan_resp = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers,
        json={"text": "Scan my X profile @alex_privacy"},
    )
    assert scan_resp.status_code == 200
    challenge_cards = [
        m for m in scan_resp.json() if m["message_type"] == "challenge_card"
    ]
    assert len(challenge_cards) == 1
    assert "secret123" not in challenge_cards[0]["payload"]["sanitized_url"]

    # User completes challenge via isolated session endpoint (OTP never hits chat logs)
    resolve_resp = client.post(
        f"/api/v1/sessions/twitter/challenge?campaign_id={campaign_id}",
        headers=headers,
        json={"code": "654321", "challenge_completed": True},
    )
    assert resolve_resp.status_code == 200
    assert resolve_resp.json()["outcome"] == "LOGGED_IN"

    history = client.get(f"/api/v1/campaigns/{campaign_id}/messages", headers=headers).json()
    assert "654321" not in json.dumps(history)
    assert any(
        m["message_type"] == "progress_update"
        and m["payload"].get("stage") == "challenge"
        for m in history
    )


def test_simulation_sandbox_conversational_flow_and_framework_comparison(monkeypatch):
    app, secret, _page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    with TestClient(app) as client:
        _run_simulation_sandbox_conversational_flow(client, secret)


def _run_simulation_sandbox_conversational_flow(client: TestClient, secret: str):

    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    thread_resp = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={
            "title": "Simulation Sandbox Thread",
            "target_platforms": ["twitter"],
            "is_simulation": True,
        },
    )
    assert thread_resp.status_code == 201
    campaign_id = thread_resp.json()["id"]

    # Unconnected platform in sandbox must emit connection card first with zero discovery
    first_prompt = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers,
        json={"text": "Scan my X handle @sim_user"},
    )
    assert first_prompt.status_code == 200
    assert [m["message_type"] for m in first_prompt.json()] == ["user_answer", "secure_entry_link"]
    assert first_prompt.json()[1]["payload"]["action"] == "sandbox_demo_notice"

    # Acknowledging the sandbox demo card runs simulated discovery (and asks for corroboration)
    first_scan = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers,
        json={"text": "Use demo account (twitter sandbox)"},
    )
    assert first_scan.status_code == 200
    assert any(m["message_type"] == "discovered_item_card" for m in first_scan.json())
    assert any(
        m["message_type"] == "agent_question"
        and "username alone cannot confirm identity" in m["payload"]["prompt"].lower()
        for m in first_scan.json()
    )

    # Confirming with profile URL corroborates identity, but without an authenticated
    # session handle match no ApprovalCard may be offered for deletion.
    corroborated = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers,
        json={"text": "Confirm @sim_user https://x.com/sim_user on twitter"},
    )
    assert corroborated.status_code == 200
    approvals = [m for m in corroborated.json() if m["message_type"] == "approval_card"]
    assert len(approvals) == 0

    # Connect session vault with matching authenticated handle so execution passes ownership guard
    from backend.api import deps
    from backend.security.vault import encode_persistent_profile_state

    repo = deps._get_in_memory_repo()
    enc = TokenEncryptor(get_settings().token_encryption_key)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.TWITTER,
        encrypted_session_state=enc.encrypt(encode_persistent_profile_state("sim://twitter")),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path="sim://twitter",
    )
    rescan = client.post(
        f"/api/v1/campaigns/{campaign_id}/messages",
        headers=headers,
        json={"text": "Confirm @sim_user https://x.com/sim_user on twitter"},
    )
    assert rescan.status_code == 200
    approvals2 = [m for m in rescan.json() if m["message_type"] == "approval_card"]
    assert len(approvals2) == 1
    approval2 = approvals2[0]["payload"]

    approve_resp = client.post(
        "/api/v1/consents/approve-card",
        headers=headers,
        json={
            "campaign_id": campaign_id,
            "confirm_token": approval2["confirm_token"],
            "footprint_ids": [i["footprint_id"] for i in approval2["items"]],
        },
    )
    assert approve_resp.status_code == 202
    job_body = _wait_for_job(client, headers, approve_resp.json()["job_id"])
    assert job_body["status"] == "completed"
    res_card = job_body["result_summary"]["result_message"]
    assert res_card["payload"]["counts"]["confirmed_removals"] >= 1
    assert res_card["payload"]["framework_execution"]["active_framework"] == "google_adk"
    assert res_card["payload"]["framework_execution"]["stages_recorded"] >= 5

    # Compare Google ADK vs Azure AI Foundry at the end of the run
    cmp_resp = client.get(
        f"/api/v1/campaigns/frameworks/compare?campaign_id={campaign_id}",
        headers=headers,
    )
    assert cmp_resp.status_code == 200
    cmp = cmp_resp.json()
    assert cmp["campaign_execution"]["orchestrator"] == "ADKOrchestrator"
    assert cmp["comparison"]["google_adk"]["orchestrator"] == "ADKOrchestrator"
    assert cmp["comparison"]["azure_foundry"]["orchestrator"] == "FoundryOrchestrator"
    assert cmp["comparison"]["google_adk"]["false_deletion_claims"] == 0
    assert cmp["comparison"]["azure_foundry"]["false_deletion_claims"] == 0


def test_supabase_migrations_idempotent_and_consistent():
    mig_dir = Path("supabase/migrations")
    migs = sorted(p.name for p in mig_dir.glob("*.sql"))
    assert migs == [
        "0001_initial_schema.sql",
        "0002_rls_policies.sql",
        "0003_pgvector_rag.sql",
        "0004_storage_buckets.sql",
        "0005_conversational_threads.sql",
        "0006_session_import_and_blocks.sql",
        "0007_consent_approval_card_binding.sql",
        "0008_durable_live_sessions_and_rates.sql",
        "0009_durable_flow_state_and_events.sql",
        "0010_execution_jobs.sql",
        "0011_daily_action_counters.sql",
        "0012_backfill_campaign_live_platforms.sql",
        "0013_verification_results_upsert.sql",
        "0014_extension_connect_codes.sql",
    ]
    sql_0001 = (mig_dir / "0001_initial_schema.sql").read_text(encoding="utf-8")
    sql_0002 = (mig_dir / "0002_rls_policies.sql").read_text(encoding="utf-8")
    sql_0005 = (mig_dir / "0005_conversational_threads.sql").read_text(encoding="utf-8")
    sql_0006 = (mig_dir / "0006_session_import_and_blocks.sql").read_text(encoding="utf-8")

    assert "oauth_token_secrets" not in sql_0001
    assert "encrypted_password" not in sql_0001
    assert "encrypted_session_state" in sql_0001
    assert "DROP TRIGGER IF EXISTS" in sql_0001
    assert "'backend_guard'" in sql_0001
    assert "'partial'" in sql_0001
    assert "DROP POLICY IF EXISTS" in sql_0002
    assert "campaign_messages" in sql_0005
    assert "approval_tokens" in sql_0005
    assert "DROP POLICY IF EXISTS" in sql_0005
    assert "encrypted_session_state" in sql_0006
    assert "consecutive_blocks" in sql_0006


def test_conversational_qa_and_greetings_answer_without_scanning(monkeypatch):
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)

    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    # Default CreateThreadRequest is safe (is_simulation=True) and accepts short 1-2 char titles like "hi"
    default_thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "hi", "target_platforms": ["twitter"]},
    )
    assert default_thread.status_code == 201
    assert default_thread.json()["is_simulation"] is True

    thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={
            "title": "Privacy Q&A",
            "target_platforms": ["twitter"],
            "is_simulation": False,
            "live_platforms": ["twitter", "instagram"],
        },
    )
    assert thread.status_code == 201
    cid = thread.json()["id"]

    # Greeting / small talk returns reply + ZERO cards and constructs ZERO connectors (zero RAG)
    def _fail_if_connector_resolved(*_args, **_kwargs):
        raise AssertionError("Greeting must never construct or resolve a connector!")

    def _fail_if_rag_called(*_args, **_kwargs):
        raise AssertionError("Greeting must never trigger RAG policy lookup!")

    with monkeypatch.context() as mp:
        mp.setattr(
            "backend.tools.gateway.ToolGateway._resolve_connector",
            _fail_if_connector_resolved,
        )
        mp.setattr(
            "backend.tools.gateway.ToolGateway.retrieve_platform_policy",
            _fail_if_rag_called,
        )

        for greet in ("hi", "thanks!", "who are you?", "what can you do?"):
            resp = client.post(
                f"/api/v1/campaigns/{cid}/messages",
                headers=headers,
                json={"text": greet},
            )
            assert resp.status_code == 200
            msgs = resp.json()
            assert [m["message_type"] for m in msgs] == ["user_answer", "agent_question"]
            assert msgs[1]["payload"]["quick_replies"] == []
            cards = [
                m
                for m in msgs
                if m["message_type"]
                in (
                    "secure_entry_link",
                    "discovered_item_card",
                    "challenge_card",
                    "approval_card",
                    "result",
                )
            ]
            assert cards == []
            assert not fake_page.deleted_urls

    # Platform privacy question STILL reaches the RAG path
    rag_calls: list[str] = []
    from backend.tools.gateway import ToolGateway as _TG

    orig_rag = _TG.retrieve_platform_policy

    def _spy_rag(self, *, platform_slug, query, top_k=3):
        rag_calls.append(platform_slug.value)
        return orig_rag(self, platform_slug=platform_slug, query=query, top_k=top_k)

    monkeypatch.setattr(_TG, "retrieve_platform_policy", _spy_rag)

    ig_q = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "How does Instagram deletion work?"},
    )
    assert ig_q.status_code == 200
    ig_types = [m["message_type"] for m in ig_q.json()]
    assert ig_types == ["user_answer", "agent_question"]
    assert "instagram" in rag_calls
    assert "instagram" in ig_q.json()[1]["payload"]["prompt"].lower()
    assert "<untrusted_content" not in ig_q.json()[1]["payload"]["prompt"]

    # Action message mentioning "insta" and "delete" targets Instagram (emits secure_entry_link when vault missing)
    insta_act = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "unlike all the post, delete comments and posts in my insta"},
    )
    assert insta_act.status_code == 200
    sec_cards = [m for m in insta_act.json() if m["message_type"] == "secure_entry_link"]
    assert len(sec_cards) == 1
    assert sec_cards[0]["payload"]["platform"] == "instagram"


def test_session_import_health_probe_failure_stores_nothing(monkeypatch):
    app, secret, _page, _tmp = _setup_test_app(
        monkeypatch, framework="google_adk", fail_probe=True
    )
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    resp = client.post(
        "/api/v1/accounts/vault/twitter/import-session",
        headers=headers,
        json={
            "storage_state": {
                "cookies": [
                    {"name": "auth_token", "value": "bad_tok", "domain": ".x.com"},
                    {"name": "ct0", "value": "bad_ct0", "domain": ".x.com"},
                    {"name": "twid", "value": "u=9003", "domain": ".x.com"},
                ],
                "origins": [],
            },
            "vault_consent_accepted": True,
        },
    )
    assert resp.status_code == 422
    assert "Nothing stored" in resp.text
    assert client.get("/api/v1/accounts/vault", headers=headers).json() == []
    assert client.get("/api/v1/sessions", headers=headers).json() == []


def test_session_material_never_leaks_across_logs_audit_api_or_sse(monkeypatch, caplog):
    import logging

    from backend.api import deps
    from backend.api.deps import get_event_bus

    secret_auth = "SECRET_AUTH_TOKEN_98765"
    secret_ct0 = "SECRET_CT0_CSRF_54321"
    secret_twid = "SECRET_TWID_VALUE_11223"
    secret_origin_val = "SECRET_LOCAL_STORAGE_99887"
    storage_state = {
        "cookies": [
            {"name": "auth_token", "value": secret_auth, "domain": ".x.com", "path": "/"},
            {"name": "ct0", "value": secret_ct0, "domain": ".x.com", "path": "/"},
            {"name": "twid", "value": secret_twid, "domain": ".x.com", "path": "/"},
        ],
        "origins": [
            {
                "origin": "https://x.com",
                "localStorage": [{"name": "session_pref", "value": secret_origin_val}],
            }
        ],
    }

    caplog.set_level(logging.DEBUG)
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    repo = deps._get_in_memory_repo()
    sess_mgr = app.dependency_overrides[get_session_manager]()

    captured_sse: list[dict] = []
    bus = get_event_bus()
    orig_publish = bus.publish

    async def _capture_publish(*, user_id, campaign_id, event_type, data):
        captured_sse.append({"event": event_type, "data": data})
        await orig_publish(
            user_id=user_id, campaign_id=campaign_id, event_type=event_type, data=data
        )

    monkeypatch.setattr(bus, "publish", _capture_publish)

    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    thread_resp = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "Leak Audit Thread", "target_platforms": ["twitter"], "is_simulation": False},
    )
    assert thread_resp.status_code == 201
    campaign_id = thread_resp.json()["id"]

    # 1. Successful import + health probe path
    import_resp = client.post(
        f"/api/v1/accounts/vault/twitter/import-session?campaign_id={campaign_id}",
        headers=headers,
        json={"storage_state": storage_state, "vault_consent_accepted": True},
    )
    assert import_resp.status_code == 201
    assert fake_page.hydrated_cookies  # Proves isolated 0700 health probe actually ran

    vault_ciphertext = repo.vault_rows[(user_id, PlatformSlug.TWITTER)]["encrypted_session_state"]

    # 2. Failed health-probe path (returns 422 and logs/audits nothing sensitive)
    fake_page.fail_probe = True
    fake_page.logged_in = False
    fail_probe_resp = client.post(
        f"/api/v1/accounts/vault/twitter/import-session?campaign_id={campaign_id}",
        headers=headers,
        json={"storage_state": storage_state, "vault_consent_accepted": True},
    )
    assert fail_probe_resp.status_code == 422

    # 3. Guided connect-session flow path (passive persistent profile + vault.session_connected)
    fake_page.fail_probe = False
    fake_page.logged_in = False
    fake_page.probe_done = False
    conn_start = client.post(
        f"/api/v1/accounts/vault/twitter/connect-session?campaign_id={campaign_id}",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert conn_start.status_code == 201
    conn_flow_id = conn_start.json()["flow_id"]
    fake_page.url = TWITTER_SELECTORS.home_url
    fake_page.selectors = {TWITTER_SELECTORS.authenticated_indicator}
    fake_page.context_cookies = [
        {
            "name": "auth_token",
            "value": "tw_guided_secret_tok",
            "domain": ".x.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    ]
    conn_poll = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{conn_flow_id}",
        headers=headers,
    )
    assert conn_poll.status_code == 200
    assert conn_poll.json()["status"] == "completed"
    conn_vault_ct = repo.vault_rows[(user_id, PlatformSlug.TWITTER)]["encrypted_session_state"]

    # 4. Block audit event path
    sess_mgr.mark_blocked(
        user_id,
        PlatformSlug.TWITTER,
        reason="Action blocked by platform",
        block_type="soft_block",
    )

    api_responses = [
        import_resp.text,
        fail_probe_resp.text,
        conn_start.text,
        conn_poll.text,
        client.get("/api/v1/accounts/vault", headers=headers).text,
        client.get("/api/v1/sessions", headers=headers).text,
        client.get("/api/v1/campaigns/audit/logs", headers=headers).text,
        client.get(f"/api/v1/campaigns/{campaign_id}/messages", headers=headers).text,
    ]
    audit_dump = json.dumps(repo.audit_logs, default=str)
    sse_dump = json.dumps(captured_sse, default=str)
    log_dump = caplog.text

    assert len(captured_sse) >= 2
    assert any(a["action"] == "vault.session_imported" for a in repo.audit_logs)
    assert any(a["action"] == "vault.session_connected" for a in repo.audit_logs)
    assert any(a["action"] == "session.blocked_by_platform" for a in repo.audit_logs)

    forbidden_markers = [
        secret_auth,
        secret_ct0,
        secret_twid,
        secret_origin_val,
        vault_ciphertext,
        conn_vault_ct,
        "gAAAAA",  # Fernet token prefix
        '"cookies"',  # Raw serialized storageState JSON
        '"origins"',
        '"localStorage"',
    ]
    for surface_name, content in [
        ("audit_logs", audit_dump),
        ("logger_output", log_dump),
        ("sse_events", sse_dump),
        *[(f"api_response_{i}", body) for i, body in enumerate(api_responses)],
    ]:
        for marker in forbidden_markers:
            assert marker not in content, f"Session material {marker!r} leaked in {surface_name}!"


def test_delete_on_unconnected_platform_emits_connection_card_and_zero_discovery(monkeypatch):
    app, secret, _fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    # Simulation mode with no active session on instagram
    sim_thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "IG Sandbox", "target_platforms": ["instagram"], "is_simulation": True},
    )
    assert sim_thread.status_code == 201
    sim_cid = sim_thread.json()["id"]

    with monkeypatch.context() as mp:
        mp.setattr(
            "backend.tools.gateway.ToolGateway.discover_platform_footprints",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("Discovery must not run before user acknowledges connection card!")
            ),
        )
        res = client.post(
            f"/api/v1/campaigns/{sim_cid}/messages",
            headers=headers,
            json={"text": "i wanna delete my instagram previous posts , likes and comments"},
        )
    assert res.status_code == 200
    emitted = res.json()
    assert [m["message_type"] for m in emitted] == ["user_answer", "secure_entry_link"]
    assert emitted[1]["payload"]["action"] == "sandbox_demo_notice"
    assert emitted[1]["payload"]["platform"] == "instagram"
    assert "demo" in emitted[1]["payload"]["message"].lower()


def test_instagram_footprint_never_yields_x_com_confirm_url(monkeypatch):
    app, secret, _fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "IG URL Check", "target_platforms": ["instagram"], "is_simulation": True},
    )
    assert thread.status_code == 201
    cid = thread.json()["id"]

    # Step 1: connection card first
    conn_resp = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "i wanna delete my instagram previous posts , likes and comments"},
    )
    assert conn_resp.status_code == 200
    assert conn_resp.json()[1]["message_type"] == "secure_entry_link"

    # Step 2: acknowledge sandbox demo notice -> runs IG discovery & builds IG confirm quick reply
    scan_resp = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": conn_resp.json()[1]["payload"]["sandbox_ack_text"]},
    )
    assert scan_resp.status_code == 200
    questions = [m for m in scan_resp.json() if m["message_type"] == "agent_question"]
    assert len(questions) == 1
    quick_replies = questions[0]["payload"]["quick_replies"]
    assert len(quick_replies) >= 1
    assert any("https://instagram.com/" in qr for qr in quick_replies)
    assert all("x.com" not in qr for qr in quick_replies)


def test_false_positive_footprint_never_carries_exempted_badge(monkeypatch):
    app, secret, _fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "Badge Check", "target_platforms": ["instagram"], "is_simulation": True},
    )
    cid = thread.json()["id"]

    client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "delete my instagram posts"},
    )
    scan_resp = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "Use demo account (instagram sandbox)"},
    )
    assert scan_resp.status_code == 200
    cards = [m for m in scan_resp.json() if m["message_type"] == "discovered_item_card"]
    assert len(cards) >= 1
    for card in cards:
        payload = card["payload"]
        assert payload["match_classification"] == "false_positive"
        assert payload["status_badge"] == "excluded"
        assert "removal_strategy" not in payload
        assert "exempted" not in json.dumps(payload).lower()


def test_sandbox_discovery_never_claims_authenticated(monkeypatch):
    app, secret, _fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "Sandbox Wording", "target_platforms": ["instagram"], "is_simulation": True},
    )
    cid = thread.json()["id"]

    client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "scan my instagram"},
    )
    scan_resp = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "Use demo account (instagram sandbox)"},
    )
    assert scan_resp.status_code == 200
    progress_msgs = [
        m["payload"]["message"]
        for m in scan_resp.json()
        if m["message_type"] == "progress_update"
    ]
    assert any("simulated discovery" in msg.lower() and "demo account" in msg.lower() for msg in progress_msgs)
    assert all("authenticated discovery" not in msg.lower() for msg in progress_msgs)


def test_connect_session_flow_launches_profile_and_transitions_to_completed(monkeypatch):
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    sess_mgr = app.dependency_overrides[get_session_manager]()
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    start_resp = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_resp.status_code == 201
    start_body = start_resp.json()
    flow_id = start_body["flow_id"]
    assert start_body["platform"] == "twitter"
    assert start_body["login_url"] == TWITTER_SELECTORS.login_url
    assert start_body["status"] == "awaiting_login"
    assert fake_page.url == TWITTER_SELECTORS.login_url
    profile_dir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.TWITTER)
    assert profile_dir.exists()

    # Initial poll while still on login URL -> awaiting_login (never clicks/types)
    poll1 = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{flow_id}",
        headers=headers,
    )
    assert poll1.status_code == 200
    assert poll1.json()["status"] == "awaiting_login"
    assert fake_page.filled == []

    # User completes sign-in passively -> valid auth_token cookie present in context
    fake_page.url = TWITTER_SELECTORS.home_url
    fake_page.selectors = {TWITTER_SELECTORS.authenticated_indicator}
    fake_page.context_cookies = [
        {
            "name": "auth_token",
            "value": "tw_passive_auth_tok",
            "domain": ".x.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    ]
    poll2 = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{flow_id}",
        headers=headers,
    )
    assert poll2.status_code == 200
    body2 = poll2.json()
    assert body2["status"] == "completed"
    assert "Twitter (X)" in (body2["account_label"] or "")
    assert body2["session_expires_at"] is not None
    assert body2["vault_status"]["profile_path"] == str(profile_dir)
    assert fake_page.closed is True
    assert fake_page.filled == []
    assert profile_dir.exists()  # Persistent profile stays on disk as the session
    assert len(client.get("/api/v1/accounts/vault", headers=headers).json()) == 1


def test_connect_session_challenge_before_cookies_yields_challenge_detected(monkeypatch):
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    start_resp = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    flow_id = start_resp.json()["flow_id"]

    # Challenge UI renders in open browser before sign-in completes
    fake_page.url = "https://x.com/account/login_challenge"
    fake_page.selectors.clear()
    fake_page.selectors.add(TWITTER_SELECTORS.challenge_code_input)

    poll = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{flow_id}",
        headers=headers,
    )
    assert poll.status_code == 200
    assert poll.json()["status"] == "challenge_detected"
    assert fake_page.closed is False

    # User completes challenge in same window -> page has valid auth_token cookie
    fake_page.selectors.clear()
    fake_page.url = TWITTER_SELECTORS.home_url
    fake_page.selectors.add(TWITTER_SELECTORS.authenticated_indicator)
    fake_page.context_cookies = [
        {
            "name": "auth_token",
            "value": "tw_post_challenge_tok",
            "domain": ".x.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    ]
    poll_done = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{flow_id}",
        headers=headers,
    )
    assert poll_done.status_code == 200
    assert poll_done.json()["status"] == "completed"


def test_connect_session_timeout_wipes_profile_and_stores_nothing(monkeypatch):
    monkeypatch.setenv("CONNECT_SESSION_TIMEOUT_SECONDS", "1")
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    sess_mgr = app.dependency_overrides[get_session_manager]()
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    start_resp = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_resp.status_code == 201
    flow_id = start_resp.json()["flow_id"]
    profile_dir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.TWITTER)
    assert profile_dir.exists()

    # Force expiry timestamp into the past cleanly
    connect_svc = get_connect_session_service()
    connect_svc._flows[UUID(flow_id)].expires_at = datetime.now(UTC) - timedelta(seconds=5)

    poll = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{flow_id}",
        headers=headers,
    )
    assert poll.status_code == 200
    assert poll.json()["status"] == "expired"
    assert fake_page.closed is True
    # Timeout leaves persistent Chrome profile untouched on disk while storing nothing in Vault
    assert profile_dir.exists()
    assert client.get("/api/v1/accounts/vault", headers=headers).json() == []
    assert client.get("/api/v1/sessions", headers=headers).json() == []


def test_no_password_field_exists_in_vault_components():
    vault_components = list(Path("frontend/src/components").rglob("*.tsx"))
    assert len(vault_components) > 0
    for tsx in vault_components:
        content = tsx.read_text(encoding="utf-8")
        assert 'type="password"' not in content
        assert "type='password'" not in content


def test_connect_session_reachability_failure_fails_without_navigating_to_login(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO)
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    sess_mgr = app.dependency_overrides[get_session_manager]()
    fake_page.reachability_ok = False
    fake_page.browser_channel = "chrome"
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    start_resp = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_resp.status_code == 201
    body = start_resp.json()
    assert body["status"] == "failed"
    assert body["detail"] == "TimeoutError: Page.goto: Timeout 15000ms exceeded."
    assert "https://www.google.com/generate_204" in fake_page.visited_urls
    assert TWITTER_SELECTORS.login_url not in fake_page.visited_urls
    assert fake_page.closed is True
    profile_dir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.TWITTER, create=False)
    # Reachability failure leaves persistent Chrome profile untouched on disk (never wiped on failure)
    assert profile_dir.exists()
    assert "browser_channel=chrome" in caplog.text
    assert "reachability=unreachable" in caplog.text

    # Polling the flow id also returns the failed status & detail
    poll = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{body['flow_id']}",
        headers=headers,
    )
    assert poll.status_code == 200
    assert poll.json()["status"] == "failed"
    assert poll.json()["detail"] == body["detail"]


def test_main_configures_root_logger_handler():
    import importlib
    import logging

    import backend.main

    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_level = root.level
    try:
        root.handlers.clear()
        importlib.reload(backend.main)
        assert len(root.handlers) >= 1
    finally:
        root.handlers[:] = orig_handlers
        root.setLevel(orig_level)


def test_connect_session_start_flow_logs_browser_channel_and_reachability(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="backend.services.connect_session_service")
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    fake_page.browser_channel = "chrome"
    fake_page.reachability_ok = True
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    resp = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert resp.status_code == 201

    info_records = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and r.name == "backend.services.connect_session_service"
        and "browser_channel" in r.getMessage()
        and "reachability=" in r.getMessage()
    ]
    assert len(info_records) == 1
    msg = info_records[0].getMessage()
    assert "browser_channel=chrome" in msg
    assert "reachability=reachable" in msg
    assert "status=204" in msg
    assert "True" not in msg and "False" not in msg


def test_persistent_profile_paths_windows_and_posix():
    from backend.integrations.social_media.browser.session_manager import (
        get_persistent_profile_path,
    )

    with tempfile.TemporaryDirectory() as tmp:
        uid = uuid4()
        win_dir = get_persistent_profile_path(
            uid,
            PlatformSlug.INSTAGRAM,
            os_name="nt",
            env={"LOCALAPPDATA": tmp},
        )
        assert win_dir == Path(tmp) / "Terminator" / "profiles" / str(uid) / "instagram"
        assert win_dir.exists()

        posix_dir = get_persistent_profile_path(
            uid,
            PlatformSlug.TWITTER,
            os_name="posix",
            env={"XDG_DATA_HOME": tmp},
        )
        assert posix_dir == Path(tmp) / "Terminator" / "profiles" / str(uid) / "twitter"
        assert posix_dir.exists()


async def test_instagram_passive_signin_and_later_erasure_reuses_persistent_profile(monkeypatch):
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    sess_mgr = app.dependency_overrides[get_session_manager]()
    registry = app.dependency_overrides[get_connector_registry]()
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    start_resp = client.post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_resp.status_code == 201
    flow_id = start_resp.json()["flow_id"]
    assert fake_page.url == "https://www.instagram.com/accounts/login/"

    # While still on /accounts/login/ -> awaiting_login
    p1 = client.get(
        f"/api/v1/accounts/vault/instagram/connect-session/{flow_id}", headers=headers
    )
    assert p1.json()["status"] == "awaiting_login"

    # Passive transition: URL leaves /accounts/login -> signed in with zero clicks or typing
    fake_page.url = "https://www.instagram.com/"
    fake_page.selectors = {'svg[aria-label="Home"]'}
    fake_page.context_cookies = [
        {
            "name": "sessionid",
            "value": "ig_live_sess_cookie",
            "domain": ".instagram.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    ]
    p2 = client.get(
        f"/api/v1/accounts/vault/instagram/connect-session/{flow_id}", headers=headers
    )
    assert p2.status_code == 200
    assert p2.json()["status"] == "completed"
    assert fake_page.filled == []

    # Later erasure run uses the SAME persistent profile without cookie hydration or login
    opened_dirs: list[Path] = []
    orig_factory = sess_mgr._page_factory

    def _recording_factory(pdir: Path):
        opened_dirs.append(pdir)
        fake_page.hydrated_cookies = []
        fake_page.logged_in = True
        return orig_factory(pdir)

    sess_mgr._page_factory = _recording_factory
    ig_connector = registry.get(PlatformSlug.INSTAGRAM)
    page, auth = await ig_connector.ensure_authenticated(user_id)
    assert auth.outcome.value == "LOGGED_IN"
    assert page is fake_page
    assert fake_page.hydrated_cookies == []  # No storageState cookie injection needed
    expected_profile = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    assert opened_dirs == [expected_profile]


def test_profile_file_lock_blocks_second_browser_launch(monkeypatch):
    app, secret, _fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    first = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert first.status_code == 201
    flow_id = first.json()["flow_id"]

    # Attempting to open a second browser on the same profile directory must fail cleanly (409)
    second = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert second.status_code == 409
    assert "already" in second.json()["detail"].lower()

    # Cancelling releases the lock so a fresh attempt can proceed cleanly
    cancel = client.delete(
        f"/api/v1/accounts/vault/twitter/connect-session/{flow_id}",
        headers=headers,
    )
    assert cancel.status_code == 200
    third = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert third.status_code == 201


async def test_persistent_profile_vault_row_passes_gate_and_reaches_agent(monkeypatch):
    from backend.api import deps
    from backend.security.vault import encode_persistent_profile_state, is_platform_connected

    app, secret, fake_page, tmp_root = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    repo = deps._get_in_memory_repo()
    sess_mgr = app.dependency_overrides[get_session_manager]()
    registry = app.dependency_overrides[get_connector_registry]()
    encryptor = TokenEncryptor(get_settings().token_encryption_key)

    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    # Create credential_vault row with mode="persistent_profile" AND intentionally stale browser_session
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )
    repo.upsert_browser_session(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        profile_dir_name="stale-old-dir",
        session_status="expired",
        expires_at=datetime.now(UTC) - timedelta(days=2),
    )

    assert is_platform_connected(repo, user_id, PlatformSlug.INSTAGRAM, encryptor=encryptor) is True

    # Ensure connector authentication also succeeds despite stale browser_sessions row
    fake_page.logged_in = True
    fake_page.authenticated_handle = "alex_privacy"
    fake_page.context_cookies = [
        {
            "name": "sessionid",
            "value": "ig_live_sess_cookie",
            "domain": ".instagram.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    ]
    ig_conn = registry.get(PlatformSlug.INSTAGRAM)
    _page, auth = await ig_conn.ensure_authenticated(user_id)
    assert auth.outcome.value == "LOGGED_IN"

    # Chat message in simulation sandbox thread passes connection gate and reaches agent pipeline
    sim_thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "IG Connected Test", "target_platforms": ["instagram"], "is_simulation": True},
    )
    assert sim_thread.status_code == 201
    sim_cid = sim_thread.json()["id"]

    resp = client.post(
        f"/api/v1/campaigns/{sim_cid}/messages",
        headers=headers,
        json={"text": "i wanna delete my instagram previous posts , likes and comments"},
    )
    assert resp.status_code == 200
    emitted = resp.json()
    assert not any(m["message_type"] == "secure_entry_link" for m in emitted)
    assert any(m["message_type"] == "discovered_item_card" for m in emitted)
    assert any(m["message_type"] in ("approval_card", "agent_question") for m in emitted)

    # Also verify live thread with connected persistent_profile passes gate cleanly
    live_thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={
            "title": "IG Live Connected",
            "target_platforms": ["instagram"],
            "is_simulation": False,
            "live_platforms": ["instagram"],
        },
    )
    assert live_thread.status_code == 201
    live_cid = live_thread.json()["id"]
    live_resp = client.post(
        f"/api/v1/campaigns/{live_cid}/messages",
        headers=headers,
        json={"text": "delete my instagram posts"},
    )
    assert live_resp.status_code == 200
    live_emitted = live_resp.json()
    assert not any(m["message_type"] == "secure_entry_link" for m in live_emitted)
    assert any(m["message_type"] == "discovered_item_card" for m in live_emitted)
    sess_mgr.release_all_locks()
    assert Path(tmp_root).exists()


def test_missing_row_fires_gate_once_and_consecutive_connected_never_emit_card(monkeypatch):
    from backend.api import deps
    from backend.security.vault import encode_persistent_profile_state

    app, secret, _fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    repo = deps._get_in_memory_repo()
    sess_mgr = app.dependency_overrides[get_session_manager]()
    encryptor = TokenEncryptor(get_settings().token_encryption_key)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    # 1. Missing vault row: turn 1 fires gate once (at most 1 card even for multiple platforms)
    thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "IG Missing Vault", "target_platforms": ["instagram"], "is_simulation": True},
    )
    assert thread.status_code == 201
    cid = thread.json()["id"]

    t1 = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "delete my instagram and facebook posts"},
    )
    assert t1.status_code == 200
    cards_t1 = [m for m in t1.json() if m["message_type"] == "secure_entry_link"]
    assert len(cards_t1) == 1

    # Consecutive unconnected turn must NOT repeat the "No Active ... Session Connected" card
    t2 = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "scan my instagram comments now"},
    )
    assert t2.status_code == 200
    cards_t2 = [m for m in t2.json() if m["message_type"] == "secure_entry_link"]
    assert len(cards_t2) == 0

    # 2. Establish active persistent_profile session -> two consecutive messages never emit connection card
    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )

    m1 = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "delete my instagram posts"},
    )
    m2 = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "also check my instagram comments"},
    )
    assert m1.status_code == 200 and m2.status_code == 200
    assert not any(m["message_type"] == "secure_entry_link" for m in m1.json())
    assert not any(m["message_type"] == "secure_entry_link" for m in m2.json())
    assert any(m["message_type"] == "discovered_item_card" for m in m1.json())
    assert any(m["message_type"] == "discovered_item_card" for m in m2.json())


def test_connect_session_cookie_expiry_and_non_24h_fallback_with_last_verified_at(monkeypatch):
    monkeypatch.setenv("PERSISTENT_SESSION_FALLBACK_DAYS", "21")
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    # Case A: session cookie on primary domain carries an explicit expiry (45 days out)
    expected_cookie_exp = datetime.now(UTC) + timedelta(days=45)
    fake_page.context_cookies = [
        {
            "name": "sessionid",
            "value": "ig_cookie_val_secret_123",
            "domain": ".instagram.com",
            "path": "/",
            "expires": expected_cookie_exp.timestamp(),
        }
    ]
    start_a = client.post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_a.status_code == 201
    flow_a = start_a.json()["flow_id"]
    fake_page.url = "https://www.instagram.com/"
    fake_page.selectors = {'svg[aria-label="Home"]'}
    poll_a = client.get(
        f"/api/v1/accounts/vault/instagram/connect-session/{flow_a}",
        headers=headers,
    )
    assert poll_a.status_code == 200
    body_a = poll_a.json()
    assert body_a["status"] == "completed"
    assert body_a["expiry_source"] == "session_cookie"
    stored_exp_a = datetime.fromisoformat(body_a["session_expires_at"])
    assert abs((stored_exp_a - expected_cookie_exp).total_seconds()) < 2.0
    assert body_a["vault_status"]["expiry_source"] == "session_cookie"
    assert body_a["vault_status"]["last_verified_at"] is not None

    # Case B: session cookie has no usable expiry (-1) -> uses configurable fallback (21d, never 24h)
    fake_page.context_cookies = [
        {
            "name": "auth_token",
            "value": "x_cookie_val_secret_456",
            "domain": ".x.com",
            "path": "/",
            "expires": -1,
        }
    ]
    start_b = client.post(
        "/api/v1/accounts/vault/twitter/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_b.status_code == 201
    flow_b = start_b.json()["flow_id"]
    fake_page.url = TWITTER_SELECTORS.home_url
    fake_page.selectors = {TWITTER_SELECTORS.authenticated_indicator}
    before_confirm = datetime.now(UTC)
    poll_b = client.get(
        f"/api/v1/accounts/vault/twitter/connect-session/{flow_b}",
        headers=headers,
    )
    after_confirm = datetime.now(UTC)
    assert poll_b.status_code == 200
    body_b = poll_b.json()
    assert body_b["status"] == "completed"
    assert body_b["expiry_source"] == "fallback_default"
    stored_exp_b = datetime.fromisoformat(body_b["session_expires_at"])
    remaining_hours = (stored_exp_b - before_confirm).total_seconds() / 3600.0
    assert 20.9 * 24 <= remaining_hours <= 21.1 * 24
    assert abs(remaining_hours - 24.0) > 100.0
    verified_b = datetime.fromisoformat(body_b["vault_status"]["last_verified_at"])
    assert before_confirm - timedelta(seconds=2) <= verified_b <= after_confirm + timedelta(seconds=2)


def test_run_mode_resolver_live_requires_all_three_and_logs_reason(monkeypatch, caplog):
    import logging

    import pytest

    from backend.api import deps
    from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
    from backend.security.vault import encode_persistent_profile_state, resolve_run_mode

    caplog.set_level(logging.INFO)
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    repo = deps._get_in_memory_repo()
    sess_mgr = app.dependency_overrides[get_session_manager]()
    registry = app.dependency_overrides[get_connector_registry]()
    encryptor = TokenEncryptor(get_settings().token_encryption_key)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    # Connect Instagram persistent profile + put real (non-demo) IG post in fake browser page
    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )
    fake_page.logged_in = True
    fake_page.context_cookies = [
        {
            "name": "sessionid",
            "value": "ig_live_sess_cookie",
            "domain": ".instagram.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
        }
    ]
    fake_page.authenticated_handle = "real_owner"
    fake_page.items = [
        DiscoveredItem(
            external_item_id="ig-real-777",
            content_type=ContentType.POST,
            source_url="https://www.instagram.com/p/real_ig_post_777/",
            text_content="Real IG post by @real_owner contact real@example.com",
            author_id="real_ig_uid",
            author_handle="real_owner",
        )
    ]

    # 1. Global simulation ON -> resolves simulated with explicit reason
    dec_sim_on = resolve_run_mode(
        user_id,
        PlatformSlug.INSTAGRAM,
        repo=repo,
        global_simulation=True,
        live_platforms=[PlatformSlug.INSTAGRAM],
        encryptor=encryptor,
    )
    assert dec_sim_on.mode == "simulated"
    assert "global_simulation_on" in dec_sim_on.reason

    # 2. Global simulation OFF, opt-in MISSING -> resolves simulated with reason recorded
    dec_opt_missing = resolve_run_mode(
        user_id,
        PlatformSlug.INSTAGRAM,
        repo=repo,
        global_simulation=False,
        live_platforms=[],
        encryptor=encryptor,
    )
    assert dec_opt_missing.mode == "simulated"
    assert "live_opt_in_missing" in dec_opt_missing.reason

    # 3. Global simulation OFF, opt-in PRESENT, vault session PRESENT -> resolves live
    dec_live = resolve_run_mode(
        user_id,
        PlatformSlug.INSTAGRAM,
        repo=repo,
        global_simulation=False,
        live_platforms=[PlatformSlug.INSTAGRAM],
        encryptor=encryptor,
    )
    assert dec_live.mode == "live"
    assert "live_authorized" in dec_live.reason

    # Verify demo fixtures are unreachable on live path (fails loudly if called directly)
    from backend.schemas.domain import AgentFramework, CampaignCreate
    from backend.tools.gateway import ToolGateway

    gw = ToolGateway(repo=repo, connectors=registry)
    camp_sim = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="Mode Check",
            target_platforms=[PlatformSlug.INSTAGRAM],
            is_simulation=False,
            live_platforms=[PlatformSlug.INSTAGRAM],
        ),
        AgentFramework.GOOGLE_ADK,
    )
    with pytest.raises(RuntimeError, match="unreachable"):
        gw._build_demo_simulator(
            user_id=user_id,
            campaign=camp_sim,
            platform_slug=PlatformSlug.INSTAGRAM,
            decision=dec_live,
            connector=registry.get(PlatformSlug.INSTAGRAM),
        )

    # 4. Thread initially created as Simulation Sandbox, then switched live via message opt-in:
    #    must invoke real connector discovery (no @demo_user) and never emit "simulated" badge.
    thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "Initially Sim", "target_platforms": ["twitter"], "is_simulation": True},
    )
    assert thread.status_code == 201
    cid = thread.json()["id"]

    # Switching Simulation Sandbox OFF + Instagram Live Opt-In ON on existing thread
    fake_page.selectors.add(INSTAGRAM_SELECTORS.authenticated_indicator)
    caplog.clear()
    live_msg = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={
            "text": "i wanna delete my instagram previous posts",
            "is_simulation": False,
            "live_platforms": ["instagram"],
        },
    )
    assert live_msg.status_code == 200
    emitted = live_msg.json()
    assert "mode=live" in caplog.text
    assert "live_authorized" in caplog.text

    cards = [m for m in emitted if m["message_type"] == "discovered_item_card"]
    assert len(cards) == 1
    assert cards[0]["payload"]["execution_mode"] == "live"
    assert cards[0]["payload"].get("removal_strategy") == "browser_session"
    assert "@demo_user" not in json.dumps(emitted)
    assert "Starting authenticated discovery" in json.dumps(emitted)
    assert "real_ig_post_777" in cards[0]["payload"]["source_url"]


async def test_simulated_verification_never_claims_dual_view_removal_and_ui_flags_match():
    from backend.integrations.social_media.simulator import SimulatedSocialConnector

    sim = SimulatedSocialConnector(
        PlatformSlug.INSTAGRAM,
        priority_order=2,
        simulated_items=[
            DiscoveredItem(
                external_item_id="sim-ig-1",
                content_type=ContentType.POST,
                source_url="https://instagram.com/demo_user/p/sim-ig-1",
                text_content="Demo item",
                author_handle="demo_user",
            )
        ],
    )
    uid = uuid4()
    await sim.delete_content(
        user_id=uid,
        external_item_id="sim-ig-1",
        source_url="https://instagram.com/demo_user/p/sim-ig-1",
    )
    probe = await sim.verify_item_removal(
        external_item_id="sim-ig-1",
        source_url="https://instagram.com/demo_user/p/sim-ig-1",
        user_id=uid,
    )
    assert "Simulated dual-view check confirmed removal" not in probe.notes
    assert "simulation" in probe.notes.lower()


async def test_persistent_profile_valid_cookie_authenticates_without_dom_or_login(monkeypatch, caplog):
    import logging

    from backend.api import deps
    from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
    from backend.security.vault import encode_persistent_profile_state

    caplog.set_level(logging.INFO)
    app, _secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    repo = deps._get_in_memory_repo()
    sess_mgr = app.dependency_overrides[get_session_manager]()
    registry = app.dependency_overrides[get_connector_registry]()
    encryptor = TokenEncryptor(get_settings().token_encryption_key)
    user_id = uuid4()

    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )

    opened_dirs: list[Path] = []
    orig_factory = sess_mgr._page_factory

    def _recording_factory(profile_dir: Path):
        opened_dirs.append(profile_dir)
        return orig_factory(profile_dir)

    sess_mgr._page_factory = _recording_factory

    # Even when the DOM authenticated_indicator is NOT present yet, a valid unexpired sessionid
    # authenticates on that exact persistent profile with zero login navigation/filling.
    fake_page.logged_in = False
    fake_page.url = INSTAGRAM_SELECTORS.home_url
    fake_page.selectors = set()
    fake_page.context_cookies = [
        {
            "name": "sessionid",
            "value": "ig_valid_session_cookie_val",
            "domain": ".instagram.com",
            "path": "/",
            "expires": (datetime.now(UTC) + timedelta(days=14)).timestamp(),
        }
    ]
    ig_conn = registry.get(PlatformSlug.INSTAGRAM)

    async def _no_login_wall(_page):
        return False

    monkeypatch.setattr(ig_conn, "_is_logged_out", _no_login_wall)

    caplog.clear()
    page, auth = await ig_conn.ensure_authenticated(user_id)
    assert auth.outcome.value == "LOGGED_IN"
    assert page is fake_page
    assert opened_dirs == [pdir]
    assert INSTAGRAM_SELECTORS.login_url not in fake_page.visited_urls
    assert fake_page.filled == []
    assert str(pdir) in caplog.text
    assert "session_cookie_found=true" in caplog.text
    assert "outcome=LOGGED_IN" in caplog.text


async def test_missing_or_expired_session_cookie_fails_closed_with_reconnect_message(monkeypatch, caplog):
    import logging

    from backend.api import deps
    from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
    from backend.security.vault import encode_persistent_profile_state

    caplog.set_level(logging.INFO)
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    repo = deps._get_in_memory_repo()
    sess_mgr = app.dependency_overrides[get_session_manager]()
    registry = app.dependency_overrides[get_connector_registry]()
    encryptor = TokenEncryptor(get_settings().token_encryption_key)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )

    ig_conn = registry.get(PlatformSlug.INSTAGRAM)

    # 1. Missing sessionid cookie fails closed cleanly (never opens login_url)
    fake_page.logged_in = False
    fake_page.context_cookies = [
        {"name": "csrftoken", "value": "only_csrf", "domain": ".instagram.com", "expires": 9999999999}
    ]
    caplog.clear()
    page_missing, auth_missing = await ig_conn.ensure_authenticated(user_id)
    assert page_missing is None
    assert auth_missing.outcome.value == "FAILED"
    assert "reconnect" in auth_missing.reason.lower()
    assert "session vault" in auth_missing.reason.lower()
    assert INSTAGRAM_SELECTORS.login_url not in fake_page.visited_urls
    assert "session_cookie_found=false" in caplog.text
    assert "outcome=FAILED" in caplog.text

    # 2. Expired sessionid cookie also fails closed via live discovery with reconnect message
    fake_page.context_cookies = [
        {
            "name": "sessionid",
            "value": "old_expired_cookie",
            "domain": ".instagram.com",
            "path": "/",
            "expires": (datetime.now(UTC) - timedelta(days=1)).timestamp(),
        }
    ]
    thread = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={
            "title": "Live IG Expired Cookie",
            "target_platforms": ["instagram"],
            "is_simulation": False,
            "live_platforms": ["instagram"],
        },
    )
    assert thread.status_code == 201
    cid = thread.json()["id"]
    resp = client.post(
        f"/api/v1/campaigns/{cid}/messages",
        headers=headers,
        json={"text": "delete my instagram posts"},
    )
    assert resp.status_code == 200
    emitted = resp.json()
    assert not any(m["message_type"] == "challenge_card" for m in emitted)
    failed_msgs = [
        m
        for m in emitted
        if m["message_type"] == "progress_update" and m["payload"].get("status") == "failed"
    ]
    assert len(failed_msgs) == 1
    assert "reconnect" in failed_msgs[0]["payload"]["message"].lower()
    assert INSTAGRAM_SELECTORS.login_url not in fake_page.visited_urls


def test_campaign_platform_label_matches_resolved_request_platform(monkeypatch):
    app, secret, _fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    # 1. Thread created with default ["twitter"], followed by an Instagram request -> label updates to ["instagram"]
    t1 = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={"title": "Privacy Cleanup (Simulation)", "target_platforms": ["twitter"], "is_simulation": True},
    )
    assert t1.status_code == 201
    cid1 = t1.json()["id"]
    assert t1.json()["target_platforms"] == ["twitter"]

    client.post(
        f"/api/v1/campaigns/{cid1}/messages",
        headers=headers,
        json={"text": "delete my instagram posts , likes and comments"},
    )
    fetched1 = client.get(f"/api/v1/campaigns/{cid1}", headers=headers)
    assert fetched1.status_code == 200
    # Per Item 18, a single message must NOT silently overwrite an existing campaign's target_platforms.
    assert fetched1.json()["target_platforms"] == ["twitter"]

    # 2. Thread created with initial_message about Instagram -> immediately labelled ["instagram"]
    t2 = client.post(
        "/api/v1/campaigns/threads",
        headers=headers,
        json={
            "title": "IG Initial Request",
            "initial_message": "scan my instagram reels and comments",
            "is_simulation": True,
        },
    )
    assert t2.status_code == 201
    assert t2.json()["target_platforms"] == ["instagram"]


async def test_cookie_domain_matching_symmetric_subdomains_and_unfiltered_read(monkeypatch, caplog):
    import logging
    from types import SimpleNamespace

    from backend.integrations.social_media.browser.playwright_page import PlaywrightBrowserPage
    from backend.security.vault import (
        cookie_matches_domain,
        has_valid_session_cookie,
        resolve_session_expiry_from_cookies,
    )

    caplog.set_level(logging.INFO)

    # 1. Symmetric dot-less / dotted / subdomain domain matching & case-insensitive session cookie name
    assert cookie_matches_domain(".instagram.com", "instagram.com") is True
    assert cookie_matches_domain("instagram.com", ".instagram.com") is True
    assert cookie_matches_domain("i.instagram.com", ".instagram.com") is True
    assert cookie_matches_domain("evil-instagram.com", "instagram.com") is False

    future_ts = (datetime.now(UTC) + timedelta(days=30)).timestamp()
    no_dot_cookie = [
        {"name": "SessionID", "value": "ig_nodot_val", "domain": "instagram.com", "expires": future_ts}
    ]
    sub_cookie = [
        {"name": "sessionid", "value": "ig_sub_val", "domain": "i.instagram.com", "expires": future_ts}
    ]
    assert has_valid_session_cookie(PlatformSlug.INSTAGRAM, no_dot_cookie)[0] is True
    assert has_valid_session_cookie(PlatformSlug.INSTAGRAM, sub_cookie)[0] is True
    res_exp = resolve_session_expiry_from_cookies(PlatformSlug.INSTAGRAM, sub_cookie)
    assert res_exp.source == "session_cookie"

    # Unrelated / off-domain cookies fail closed
    unrelated = [
        {"name": "csrftoken", "value": "csrf123", "domain": ".instagram.com", "expires": future_ts},
        {"name": "sessionid", "value": "spoof", "domain": "evil-instagram.com", "expires": future_ts},
    ]
    ok_unrelated, reason_unrelated = has_valid_session_cookie(PlatformSlug.INSTAGRAM, unrelated)
    assert ok_unrelated is False
    assert reason_unrelated == "session_cookie_missing"

    # 2. PlaywrightBrowserPage.get_context_cookies returns ALL cookies with zero URL/domain filter
    class _CookieCtx:
        def __init__(self):
            self.pages = [SimpleNamespace(url="https://www.instagram.com/", goto=lambda *_a, **_k: None)]
            self.called_with_args = []

        async def cookies(self, *args):
            self.called_with_args.append(args)
            return [
                {"name": "sessionid", "value": "ctx_sess", "domain": ".instagram.com", "expires": future_ts, "httpOnly": True, "path": "/"},
                {"name": "other_site", "value": "other_val", "domain": ".facebook.com", "expires": future_ts, "httpOnly": False, "path": "/"},
            ]

        async def close(self):
            return None

    fake_ctx = _CookieCtx()
    pw_page = PlaywrightBrowserPage(profile_dir=Path(tempfile.gettempdir()))
    pw_page._context = fake_ctx
    all_cookies = await pw_page.get_context_cookies()
    assert fake_ctx.called_with_args == [()]  # Zero URL/domain filtering arguments passed
    assert len(all_cookies) == 2

    # 3. Connect-session logs cookie metadata (name/domain/path/expires/httpOnly) & profile_path without values
    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    start_r = client.post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_r.status_code == 201
    fid = start_r.json()["flow_id"]
    secret_ig_cookie_val = "SuperSecretSessionCookieNeverLogged999"
    fake_page.url = "https://www.instagram.com/"
    fake_page.selectors = {'svg[aria-label="Home"]'}
    fake_page.context_cookies = [
        {
            "name": "sessionid",
            "value": secret_ig_cookie_val,
            "domain": "instagram.com",
            "path": "/",
            "expires": future_ts,
            "httpOnly": True,
        },
        {
            "name": "unrelated",
            "value": "other",
            "domain": ".example.com",
            "path": "/",
            "expires": future_ts,
        },
    ]
    caplog.clear()
    poll_r = client.get(
        f"/api/v1/accounts/vault/instagram/connect-session/{fid}",
        headers=headers,
    )
    assert poll_r.status_code == 200
    assert poll_r.json()["expiry_source"] == "session_cookie"
    assert "total_context_cookies=2" in caplog.text
    assert '"name": "sessionid"' in caplog.text
    assert '"domain": "instagram.com"' in caplog.text
    assert '"httpOnly": true' in caplog.text
    assert "profile_path=" in caplog.text
    assert secret_ig_cookie_val not in caplog.text


async def test_no_failure_path_deletes_persistent_profile_directory(monkeypatch):
    from backend.api import deps
    from backend.security.vault import encode_persistent_profile_state

    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    repo = deps._get_in_memory_repo()
    sess_mgr = app.dependency_overrides[get_session_manager]()
    registry = app.dependency_overrides[get_connector_registry]()
    encryptor = TokenEncryptor(get_settings().token_encryption_key)
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    pdir = sess_mgr.persistent_profile_path(user_id, PlatformSlug.INSTAGRAM)
    marker = pdir / "Local State"
    marker.write_text("chrome-profile-data", encoding="utf-8")

    # 1. Reachability failure preserves profile dir
    fake_page.reachability_ok = False
    r_fail = client.post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert r_fail.status_code == 201 and r_fail.json()["status"] == "failed"
    assert pdir.exists() and marker.exists()

    # 2. Timeout preserves profile dir
    fake_page.reachability_ok = True
    r_start = client.post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert r_start.status_code == 201
    fid = r_start.json()["flow_id"]
    get_connect_session_service()._flows[UUID(fid)].expires_at = datetime.now(UTC) - timedelta(seconds=5)
    r_exp = client.get(f"/api/v1/accounts/vault/instagram/connect-session/{fid}", headers=headers)
    assert r_exp.json()["status"] == "expired"
    assert pdir.exists() and marker.exists()

    # 3. Authentication / discovery failure (unrelated cookies only) preserves profile dir
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=encryptor.encrypt(encode_persistent_profile_state(str(pdir))),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
        profile_path=str(pdir),
    )
    fake_page.logged_in = False
    fake_page.context_cookies = [
        {"name": "csrftoken", "value": "only_csrf", "domain": ".instagram.com", "expires": 9999999999}
    ]
    ig_conn = registry.get(PlatformSlug.INSTAGRAM)
    page, auth = await ig_conn.ensure_authenticated(user_id)
    assert page is None and auth.outcome.value == "FAILED"
    assert pdir.exists() and marker.exists()

    # 4. Explicit user disconnect deletes persistent profile dir
    del_resp = client.delete("/api/v1/accounts/vault/instagram", headers=headers)
    assert del_resp.status_code == 200
    assert not pdir.exists()


async def test_anonymous_visitor_cookies_fail_signin_and_challenge_writes_no_vault(monkeypatch):
    from backend.api import deps
    from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
    from backend.security.vault import ANONYMOUS_VISITOR_COOKIES, has_valid_session_cookie

    assert ANONYMOUS_VISITOR_COOKIES == frozenset(
        {"csrftoken", "datr", "mid", "ig_did", "wd", "dpr"}
    )

    app, secret, fake_page, _tmp = _setup_test_app(monkeypatch, framework="google_adk")
    client = TestClient(app)
    repo = deps._get_in_memory_repo()
    registry = app.dependency_overrides[get_connector_registry]()
    user_id = uuid4()
    headers = _make_auth_header(user_id, secret)

    future_ts = (datetime.now(UTC) + timedelta(days=30)).timestamp()
    anon_cookies = [
        {"name": n, "value": f"anon_{n}", "domain": ".instagram.com", "path": "/", "expires": future_ts}
        for n in ("csrftoken", "datr", "mid", "ig_did", "wd", "dpr")
    ]
    assert has_valid_session_cookie(PlatformSlug.INSTAGRAM, anon_cookies) == (
        False,
        "session_cookie_missing",
    )

    # 1. Start connect-session: even when URL leaves /accounts/login and Home selector is present,
    #    a context holding ONLY the 6 anonymous cookies must NEVER mark sign-in complete or write Vault.
    start_resp = client.post(
        "/api/v1/accounts/vault/instagram/connect-session",
        headers=headers,
        json={"vault_consent_accepted": True},
    )
    assert start_resp.status_code == 201
    fid = start_resp.json()["flow_id"]

    fake_page.url = "https://www.instagram.com/"
    fake_page.selectors = {INSTAGRAM_SELECTORS.authenticated_indicator}
    fake_page.context_cookies = anon_cookies

    poll_anon = client.get(
        f"/api/v1/accounts/vault/instagram/connect-session/{fid}",
        headers=headers,
    )
    assert poll_anon.status_code == 200
    assert poll_anon.json()["status"] == "awaiting_login"
    assert client.get("/api/v1/accounts/vault", headers=headers).json() == []
    assert repo.get_vault_status(user_id, PlatformSlug.INSTAGRAM) is None

    # 2. Captcha/checkpoint challenge page enters challenge_detected and writes NO vault connection
    fake_page.url = "https://www.instagram.com/challenge/?next=/"
    fake_page.selectors = {'iframe[title*="reCAPTCHA"]'}
    poll_ch = client.get(
        f"/api/v1/accounts/vault/instagram/connect-session/{fid}",
        headers=headers,
    )
    assert poll_ch.status_code == 200
    assert poll_ch.json()["status"] == "challenge_detected"
    assert "verification challenge" in poll_ch.json()["detail"].lower()
    assert repo.get_vault_status(user_id, PlatformSlug.INSTAGRAM) is None

    # 3. Once sessionid arrives on .instagram.com, sign-in succeeds and writes Vault row
    fake_page.url = INSTAGRAM_SELECTORS.home_url
    fake_page.selectors = {INSTAGRAM_SELECTORS.authenticated_indicator}
    fake_page.context_cookies = [
        *anon_cookies,
        {"name": "sessionid", "value": "ig_real_sess_888", "domain": ".instagram.com", "path": "/", "expires": future_ts},
    ]
    poll_ok = client.get(
        f"/api/v1/accounts/vault/instagram/connect-session/{fid}",
        headers=headers,
    )
    assert poll_ok.status_code == 200
    assert poll_ok.json()["status"] == "completed"
    assert poll_ok.json()["expiry_source"] == "session_cookie"
    assert repo.get_vault_status(user_id, PlatformSlug.INSTAGRAM) is not None

    # 4. Re-verify on read: ensure_authenticated succeeds with sessionid, then if sessionid disappears
    #    from context on next read, it fails with reconnect_required without opening login_url.
    ig_conn = registry.get(PlatformSlug.INSTAGRAM)
    page1, auth1 = await ig_conn.ensure_authenticated(user_id)
    assert auth1.outcome.value == "LOGGED_IN"
    assert page1 is fake_page

    fake_page.context_cookies = anon_cookies
    fake_page.visited_urls.clear()
    page2, auth2 = await ig_conn.ensure_authenticated(user_id)
    assert page2 is None
    assert auth2.outcome.value == "FAILED"
    assert "reconnect_required" in auth2.reason.lower()
    assert INSTAGRAM_SELECTORS.login_url not in fake_page.visited_urls





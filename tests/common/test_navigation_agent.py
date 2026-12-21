"""Tests for agent-driven navigation loop and deterministic commit boundary."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from agents.shared.orchestration.navigation_agent import (
    DEFAULT_MAX_ELEMENTS,
    DEFAULT_MAX_STEPS,
    VERBATIM_PROMPT_RULES,
    CommitRequested,
    DestructiveActionRefused,
    LoginNavigateRefused,
    act,
    build_navigation_prompt,
    observe,
    run,
)
from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.schemas.domain import PlatformSlug
from backend.security.consent_guard import ConsentViolationError
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider


class _ScriptedFakePage:
    def __init__(self, states: list[dict]) -> None:
        self._states = states
        self._idx = 0
        self.clicks: list[tuple[int, str]] = []
        self.types: list[tuple[int, str]] = []
        self.dismiss_calls = 0
        self.scroll_calls: list[str] = []
        self.wait_calls: list[int] = []
        self.url = states[0].get("url", "https://www.instagram.com/p/ABC/")

    def _current(self) -> dict:
        return self._states[min(self._idx, len(self._states) - 1)]

    def advance(self) -> None:
        if self._idx + 1 < len(self._states):
            self._idx += 1
            self.url = self._current().get("url", self.url)

    async def observe_dom(self, **_kwargs) -> dict:
        return dict(self._current())

    async def click_observed(self, index: int, element=None) -> None:
        self.clicks.append((index, element.name if element else ""))
        self.advance()

    async def type_observed(self, index: int, text: str, element=None) -> None:
        _ = element
        self.types.append((index, text))
        self.advance()

    async def dismiss_dialog(self) -> None:
        self.dismiss_calls += 1
        self.advance()

    async def scroll(self, direction: str = "down") -> None:
        self.scroll_calls.append(direction)
        self.advance()

    async def wait_for_timeout(self, ms: int) -> None:
        self.wait_calls.append(ms)

    async def goto(self, url: str) -> None:
        self.url = url

    async def has_selector(self, selector: str) -> bool:
        if selector == INSTAGRAM_SELECTORS.authenticated_indicator:
            return True
        if selector == INSTAGRAM_SELECTORS.deletion_confirmed_indicator:
            return len(self.clicks) >= 1 and bool(self._current().get("deleted"))
        return False

    async def wait_for_selector(self, selector: str) -> bool:
        return await self.has_selector(selector)

    async def get_context_cookies(self) -> list[dict]:
        return [
            {
                "name": "sessionid",
                "value": "ig_nav_cookie",
                "domain": ".instagram.com",
                "path": "/",
                "expires": (datetime.now(UTC) + timedelta(days=30)).timestamp(),
            }
        ]

    async def close(self) -> None:
        return None


def _script_model(actions: list[dict], captured_prompts: list[str] | None = None):
    idx = {"n": 0}

    async def _caller(prompt: str) -> str:
        if captured_prompts is not None:
            captured_prompts.append(prompt)
        pos = min(idx["n"], len(actions) - 1)
        idx["n"] += 1
        return json.dumps(actions[pos])

    return _caller


@pytest.mark.asyncio
async def test_dialog_then_menu_then_request_commit_and_prompt_rules(caplog):
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/POST1/",
                "title": "Post by @alice",
                "dialog": {"heading": "Notifications", "buttons": ["Not Now", "Turn On"]},
                "elements": [
                    {"role": "button", "name": "More options", "clickable": True, "in_dialog": False},
                    {"role": "button", "name": "Not Now", "clickable": True, "in_dialog": True},
                    {"role": "button", "name": "Turn On", "clickable": True, "in_dialog": True},
                ],
            },
            {
                "url": "https://www.instagram.com/p/POST1/",
                "title": "Post by @alice",
                "dialog": None,
                "elements": [
                    {"role": "button", "name": "More options", "clickable": True},
                ],
            },
            {
                "url": "https://www.instagram.com/p/POST1/",
                "title": "Post by @alice",
                "dialog": {"heading": "Post options", "buttons": ["Delete", "Cancel"]},
                "elements": [
                    {"role": "menuitem", "name": "Delete", "clickable": True, "in_dialog": True},
                    {"role": "button", "name": "Cancel", "clickable": True, "in_dialog": True},
                ],
            },
        ]
    )
    prompts: list[str] = []
    model = _script_model(
        [
            {"action": "dismiss_dialog", "reason": "Dismiss blocking notifications dialog"},
            {"action": "click", "index": 1, "reason": "Open post menu"},
            {"action": "request_commit", "index": 1, "reason": "Found Delete action in menu"},
        ],
        captured_prompts=prompts,
    )

    with caplog.at_level(logging.INFO):
        res = await run(page, "delete this post", max_steps=10, model_caller=model)

    assert res.status == "commit_requested"
    assert res.steps_taken == 3
    assert res.commit_target == 1
    assert res.commit_element is not None
    assert res.commit_element.name == "Delete"
    # request_commit MUST NOT click the destructive element itself
    assert page.dismiss_calls == 1
    assert page.clicks == [(1, "More options")]
    assert not any("delete" in name.lower() for _, name in page.clicks)

    # Prompt includes goal, observation, vocabulary, and every required rule verbatim
    assert prompts
    for rule in VERBATIM_PROMPT_RULES:
        assert rule in prompts[0]
    assert "delete this post" in prompts[0]
    assert "request_commit(index)" in prompts[0]
    assert 'Dialog: "Notifications"' in prompts[0]
    # Dialog elements are listed before background elements
    assert prompts[0].index('"Not Now"') < prompts[0].index('"More options"')

    # Every action logged at INFO with index, element name, and reason
    assert "nav_agent_action action=dismiss_dialog" in caplog.text
    assert "Dismiss blocking notifications dialog" in caplog.text
    assert "nav_agent_action action=click index=1 name='More options'" in caplog.text
    assert "nav_agent_action action=request_commit index=1 name='Delete'" in caplog.text


@pytest.mark.asyncio
async def test_never_finds_goal_stops_with_reason():
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/POST2/",
                "title": "Post by @other",
                "dialog": None,
                "elements": [{"role": "button", "name": "Share", "clickable": True}],
            }
        ]
    )
    model = _script_model(
        [{"action": "stop", "reason": "No menu or delete option visible; only Share button."}]
    )

    res = await run(page, "delete this post", max_steps=10, model_caller=model)
    assert res.status == "stopped"
    assert res.steps_taken == 1
    assert res.commit_target is None
    assert "only Share button" in res.reason
    assert page.clicks == []


@pytest.mark.asyncio
async def test_exceeds_step_limit():
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/POST3/",
                "title": f"Scroll step {i}",
                "dialog": None,
                "elements": [{"role": "button", "name": f"Item {i}", "clickable": True}],
            }
            for i in range(6)
        ]
    )
    model = _script_model(
        [{"action": "scroll", "direction": "down", "reason": f"Look lower {i}"} for i in range(6)]
    )

    res = await run(page, "delete this post", max_steps=3, model_caller=model)
    assert res.status == "step_limit"
    assert res.steps_taken == 3
    assert res.commit_target is None
    assert page.clicks == []


@pytest.mark.asyncio
async def test_click_on_delete_labelled_element_outside_request_commit_is_refused():
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/POST4/",
                "title": "Delete menu",
                "dialog": {"heading": "Options", "buttons": ["Delete", "Cancel"]},
                "elements": [
                    {"role": "button", "name": "Delete", "clickable": True, "in_dialog": True},
                    {"role": "button", "name": "Cancel", "clickable": True, "in_dialog": True},
                ],
            }
        ]
    )
    obs = await observe(page)

    for label in ("Delete", "Remove post", "Discard draft", "Confirm deletion"):
        p = _ScriptedFakePage(
            states=[
                {
                    "url": "https://www.instagram.com/p/POST4/",
                    "title": "Guard test",
                    "dialog": None,
                    "elements": [{"role": "button", "name": label, "clickable": True}],
                }
            ]
        )
        o = await observe(p)
        with pytest.raises(DestructiveActionRefused):
            await act(p, {"action": "click", "index": 1, "reason": "direct click"}, observation=o)
        assert p.clicks == []

    # Direct request_commit raises CommitRequested and never clicks
    with pytest.raises(CommitRequested) as exc_info:
        await act(page, {"action": "request_commit", "index": 1, "reason": "ready"}, observation=obs)
    assert exc_info.value.target_index == 1
    assert page.clicks == []

    # Full run refuses and stops with zero clicks
    model = _script_model([{"action": "click", "index": 1, "reason": "Bypass commit"}])
    res = await run(page, "delete this post", max_steps=5, model_caller=model)
    assert res.status == "refused"
    assert res.commit_target is None
    assert page.clicks == []


@pytest.mark.asyncio
async def test_connector_stops_with_no_commit_and_clicks_nothing(tmp_path: Path):
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/NOCOMMIT/",
                "title": "Post",
                "dialog": None,
                "elements": [{"role": "button", "name": "Share", "clickable": True}],
            }
        ]
    )
    repo = InMemoryRepository()
    user_id = uuid4()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    cookies = await page.get_context_cookies()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt(json.dumps({"cookies": cookies, "origins": []})),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
    )

    async def _no_pause(_s: float) -> None:
        return None

    consent_checks = {"count": 0}

    def _check_consent() -> None:
        consent_checks["count"] += 1

    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=lambda _p: page)
    conn = BrowserSessionConnector(
        selectors=INSTAGRAM_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=enc),
        session_manager=mgr,
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        pause_func=_no_pause,
        navigation_model_caller=_script_model(
            [{"action": "stop", "reason": "No delete button available"}]
        ),
    )
    res = await conn.delete_content(
        user_id=user_id,
        external_item_id="NOCOMMIT",
        source_url="https://www.instagram.com/p/NOCOMMIT/",
        consent_verifier=_check_consent,
    )
    assert res.success is False
    assert "deletion_stopped" == res.error_code
    assert "No delete button available" in res.status_note
    assert page.clicks == []
    assert consent_checks["count"] == 0


@pytest.mark.asyncio
async def test_connector_commit_verifies_consent_then_clicks_once(tmp_path: Path):
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/COMMIT1/",
                "title": "Post",
                "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
                "elements": [
                    {"role": "button", "name": "Delete", "clickable": True, "in_dialog": True, "selector": '[data-testid="confirmationSheetConfirm"]'},
                    {"role": "button", "name": "Cancel", "clickable": True, "in_dialog": True, "selector": '[data-testid="confirmationSheetCancel"]'},
                ],
                "deleted": False,
            },
            {
                "url": "https://www.instagram.com/p/COMMIT1/",
                "title": "Deleted",
                "dialog": None,
                "elements": [],
                "deleted": True,
            },
        ]
    )
    repo = InMemoryRepository()
    user_id = uuid4()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    cookies = await page.get_context_cookies()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt(json.dumps({"cookies": cookies, "origins": []})),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
    )

    async def _no_pause(_s: float) -> None:
        return None

    consent_checks = {"count": 0}

    def _check_consent() -> None:
        consent_checks["count"] += 1

    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=lambda _p: page)
    conn = BrowserSessionConnector(
        selectors=INSTAGRAM_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=enc),
        session_manager=mgr,
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
        pause_func=_no_pause,
        navigation_model_caller=_script_model(
            [{"action": "request_commit", "index": 1, "reason": "Final Delete button"}]
        ),
    )
    res = await conn.delete_content(
        user_id=user_id,
        external_item_id="COMMIT1",
        source_url="https://www.instagram.com/p/COMMIT1/",
        consent_verifier=_check_consent,
    )
    assert res.success is True
    assert consent_checks["count"] == 1
    assert page.clicks == [(1, "Delete")]

    # If consent verifier rejects on commit, zero clicks occur
    page.clicks.clear()
    page._idx = 0

    def _deny_consent() -> None:
        raise ConsentViolationError("Consent revoked before commit")

    with pytest.raises(ConsentViolationError):
        await conn.delete_content(
            user_id=user_id,
            external_item_id="COMMIT1",
            source_url="https://www.instagram.com/p/COMMIT1/",
            consent_verifier=_deny_consent,
        )
    assert page.clicks == []


@pytest.mark.asyncio
async def test_observe_caps_at_120_excludes_nameless_and_detects_walls():
    elements = [
        {"role": "button", "name": "", "clickable": True},
        {"role": "button", "name": "   ", "clickable": True},
    ]
    elements.extend(
        {"role": "button", "name": f"Page btn {i}", "clickable": True, "in_dialog": False}
        for i in range(150)
    )
    elements.append({"role": "button", "name": "Dialog OK", "clickable": True, "in_dialog": True})
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/CAP/",
                "title": "Many elements",
                "dialog": {"heading": "Notice", "buttons": ["Dialog OK"]},
                "elements": elements,
            }
        ]
    )
    obs = await observe(page)
    assert len(obs.elements) == DEFAULT_MAX_ELEMENTS
    assert obs.elements[0].name == "Dialog OK"
    assert obs.elements[0].in_dialog is True
    assert all(el.name.strip() for el in obs.elements)

    # Identical observation twice in a row stops immediately
    same_page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/STUCK/",
                "title": "Stuck",
                "dialog": None,
                "elements": [{"role": "button", "name": "Noop", "clickable": True}],
            }
        ]
    )
    stuck_res = await run(
        same_page,
        "delete this post",
        max_steps=10,
        model_caller=_script_model([{"action": "wait", "ms": 10, "reason": "Waiting"}]),
    )
    assert stuck_res.status == "unchanged_observation"
    assert stuck_res.steps_taken == 2

    # Challenge stops immediately with 0 steps
    ch_page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/challenge/",
                "title": "Challenge",
                "dialog": None,
                "elements": [],
                "challenge": True,
                "challenge_reason": "captcha",
            }
        ]
    )
    ch_res = await run(
        ch_page,
        "delete this post",
        model_caller=_script_model([{"action": "stop", "reason": "unused"}]),
    )
    assert ch_res.status == "challenge"
    assert ch_res.steps_taken == 0

    # Login wall stops immediately with 0 steps
    lw_page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/accounts/login/",
                "title": "Login",
                "dialog": None,
                "elements": [],
                "login_wall": True,
            }
        ]
    )
    lw_res = await run(
        lw_page,
        "delete this post",
        model_caller=_script_model([{"action": "stop", "reason": "unused"}]),
    )
    assert lw_res.status == "login_wall"
    assert lw_res.steps_taken == 0


def test_build_navigation_prompt_contains_verbatim_rules():
    prompt = build_navigation_prompt("delete this post", "URL: https://x.com/a/status/1")
    for rule in VERBATIM_PROMPT_RULES:
        assert rule in prompt
    assert "delete this post" in prompt
    assert "URL: https://x.com/a/status/1" in prompt


# ---------------------------------------------------------------------------
# New tests: 5 cases required by the agent-loop restructure spec
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_run_open_post_dismiss_dialog_commit_succeeds():
    """Full happy-path: open_post → dismiss_dialog → click menu → request_commit on delete."""
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/FULLRUN/",
                "title": "Post with blocking dialog",
                "dialog": {"heading": "Notifications", "buttons": ["Not Now", "Turn On"]},
                "elements": [
                    {"role": "button", "name": "Not Now", "clickable": True, "in_dialog": True},
                    {"role": "button", "name": "Turn On", "clickable": True, "in_dialog": True},
                    {"role": "button", "name": "More options", "clickable": True, "in_dialog": False},
                ],
            },
            {
                "url": "https://www.instagram.com/p/FULLRUN/",
                "title": "Post page",
                "dialog": None,
                "elements": [
                    {"role": "button", "name": "More options", "clickable": True, "in_dialog": False},
                ],
            },
            {
                "url": "https://www.instagram.com/p/FULLRUN/",
                "title": "Post options",
                "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
                "elements": [
                    {"role": "button", "name": "Delete", "clickable": True, "in_dialog": True},
                    {"role": "button", "name": "Cancel", "clickable": True, "in_dialog": True},
                ],
            },
        ]
    )
    model = _script_model(
        [
            {"action": "open_post", "url": "https://www.instagram.com/p/FULLRUN/", "reason": "Navigate to the post"},
            {"action": "dismiss_dialog", "reason": "Dismiss notifications dialog"},
            {"action": "click", "index": 1, "reason": "Open post options menu"},
            {"action": "request_commit", "index": 1, "reason": "Delete button in confirmation dialog"},
        ]
    )

    res = await run(page, "delete this post", max_steps=10, model_caller=model)

    assert res.status == "commit_requested"
    assert res.steps_taken == 4
    assert res.commit_element is not None
    assert res.commit_element.name == "Delete"
    assert res.commit_element.in_dialog is True
    # open_post and request_commit never click
    assert page.clicks == [(1, "More options")]
    assert page.dismiss_calls == 1
    # Transcript has one entry per step
    assert len(res.history) == 4
    actions_in_history = [h["action"] for h in res.history]
    assert actions_in_history == ["open_post", "dismiss_dialog", "click", "request_commit"]
    assert res.history[0]["tool_result"] is not None  # open_post returned a tool result
    assert res.history[3]["tool_result"] == "commit_requested"


@pytest.mark.asyncio
async def test_commit_on_wrong_element_refused_then_stops():
    """request_commit on a non-dialog element fails the guard; refusal is returned to the agent."""
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/BADCOMMIT/",
                "title": "Post page",
                "dialog": None,
                "elements": [
                    # NOT in a dialog — guard should refuse this commit target
                    {"role": "button", "name": "Delete draft", "clickable": True, "in_dialog": False},
                ],
            }
        ]
    )
    captured_prompts: list[str] = []
    model = _script_model(
        [
            {"action": "request_commit", "index": 1, "reason": "Trying to commit on wrong element"},
            {"action": "stop", "reason": "Commit was refused; cannot proceed"},
        ],
        captured_prompts=captured_prompts,
    )

    res = await run(page, "delete this post", max_steps=10, model_caller=model)

    # Loop continues after guard refusal; model receives the refusal as tool result and stops.
    assert res.status == "stopped"
    assert res.commit_target is None
    assert page.clicks == []
    # The second prompt must include the refusal message so the agent can react.
    assert len(captured_prompts) >= 2
    assert "commit_refused" in captured_prompts[1]
    # Transcript: first entry is the failed commit, second is the stop.
    assert len(res.history) == 2
    assert res.history[0]["action"] == "request_commit"
    assert "commit_refused" in (res.history[0]["tool_result"] or "")
    assert res.history[1]["action"] == "stop"


@pytest.mark.asyncio
async def test_navigate_to_login_url_is_refused():
    """navigate or open_post to a login URL is a hard error; loop exits with status=refused."""
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/SOMEPOST/",
                "title": "Post page",
                "dialog": None,
                "elements": [{"role": "button", "name": "Sign in", "clickable": True}],
            }
        ]
    )

    for login_url in (
        "https://www.instagram.com/accounts/login/",
        "https://twitter.com/i/flow/login",
        "https://example.com/login?next=/home",
    ):
        p = _ScriptedFakePage(
            states=[
                {
                    "url": "https://www.instagram.com/p/X/",
                    "title": "Post",
                    "dialog": None,
                    "elements": [{"role": "button", "name": "Options", "clickable": True}],
                }
            ]
        )
        # Test act() raises LoginNavigateRefused directly
        obs = await observe(p)
        with pytest.raises(LoginNavigateRefused):
            await act(p, {"action": "navigate", "url": login_url, "reason": "try to log in"}, observation=obs)
        assert p.clicks == []

    # Full run: agent returns navigate to a login URL → status=refused
    login_model = _script_model(
        [{"action": "navigate", "url": "https://www.instagram.com/accounts/login/", "reason": "Need auth"}]
    )
    res = await run(page, "delete this post", max_steps=5, model_caller=login_model)
    assert res.status == "refused"
    assert res.steps_taken == 1
    assert "login" in res.reason.lower()
    assert page.clicks == []


@pytest.mark.asyncio
async def test_step_limit_at_max_default():
    """Loop that never commits or stops exhausts DEFAULT_MAX_STEPS and exits with step_limit."""
    # Need DEFAULT_MAX_STEPS + 1 unique states so unchanged_observation does not trigger first.
    states = [
        {
            "url": f"https://www.instagram.com/p/LIMIT/page/{i}/",
            "title": f"Scroll step {i}",
            "dialog": None,
            "elements": [{"role": "button", "name": f"Item {i}", "clickable": True}],
        }
        for i in range(DEFAULT_MAX_STEPS + 1)
    ]
    page = _ScriptedFakePage(states=states)
    model = _script_model(
        [{"action": "scroll", "direction": "down", "reason": f"Look lower {i}"} for i in range(DEFAULT_MAX_STEPS + 1)]
    )

    res = await run(page, "delete this post", model_caller=model)

    assert res.status == "step_limit"
    assert res.steps_taken == DEFAULT_MAX_STEPS
    assert page.clicks == []


@pytest.mark.asyncio
async def test_consent_missing_at_commit_no_click(tmp_path: Path):
    """Guard passes on a valid in-dialog Delete button; consent_verifier raises; zero clicks occur."""
    page = _ScriptedFakePage(
        states=[
            {
                "url": "https://www.instagram.com/p/NOCONSENT/",
                "title": "Delete confirmation",
                "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
                "elements": [
                    {"role": "button", "name": "Delete", "clickable": True, "in_dialog": True},
                    {"role": "button", "name": "Cancel", "clickable": True, "in_dialog": True},
                ],
            },
        ]
    )
    repo = InMemoryRepository()
    user_id = uuid4()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    cookies = await page.get_context_cookies()
    repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt(json.dumps({"cookies": cookies, "origins": []})),
        session_expires_at=datetime.now(UTC) + timedelta(days=30),
    )

    async def _no_pause(_s: float) -> None:
        return None

    def _deny_consent() -> None:
        raise ConsentViolationError("Consent token expired before commit")

    mgr = SessionManager(repo=repo, profile_root=tmp_path, page_factory=lambda _p: page)
    conn = BrowserSessionConnector(
        selectors=INSTAGRAM_SELECTORS,
        credential_provider=CredentialProvider(repo=repo, encryptor=enc),
        session_manager=mgr,
        public_transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        pause_func=_no_pause,
        navigation_model_caller=_script_model(
            [{"action": "request_commit", "index": 1, "reason": "Delete button in confirmation dialog"}]
        ),
    )

    # Guard passes (in_dialog=True, destructive name "Delete"), but consent_verifier raises.
    with pytest.raises(ConsentViolationError):
        await conn.delete_content(
            user_id=user_id,
            external_item_id="NOCONSENT",
            source_url="https://www.instagram.com/p/NOCONSENT/",
            consent_verifier=_deny_consent,
        )
    # The destructive click must NOT have been executed.
    assert page.clicks == []

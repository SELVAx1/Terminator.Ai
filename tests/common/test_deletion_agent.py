"""Tests for agents/shared/orchestration/deletion_agent.py."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from agents.shared.orchestration.deletion_agent import (
    DeletionStepRecord,
    _build_deletion_prompt,
    run_deletion,
    verify_deletion,
)
from agents.shared.orchestration.navigation_agent import CLOSED_ACTION_NAMES


class _FakePage:
    """Minimal fake page for deletion agent tests."""

    def __init__(self, states: list[dict[str, Any]]) -> None:
        self._states = states
        self._idx = 0
        self.clicks: list[tuple[int, str | None]] = []

    def _current(self) -> dict[str, Any]:
        return self._states[min(self._idx, len(self._states) - 1)]

    async def observe_dom(self, **_kwargs) -> dict[str, Any]:
        return self._current()

    async def click_observed(self, index: int, element: Any = None) -> None:
        name = element.name if element is not None else None
        self.clicks.append((index, name))
        self._idx = min(self._idx + 1, len(self._states) - 1)

    async def wait_for_selector(self, selector: str) -> bool:
        return bool(self._current().get("deleted"))


def _make_model(script: list[dict[str, Any]]) -> Any:
    """Scripted model: returns actions in order; repeats last on overflow."""
    idx = 0

    async def _caller(_prompt: str) -> str:
        nonlocal idx
        action = script[min(idx, len(script) - 1)]
        idx += 1
        return json.dumps(action)

    return _caller


# ---------------------------------------------------------------------------
# 1. click tool refuses destructive element (returned as tool result, not exit)
# ---------------------------------------------------------------------------
async def test_click_refuses_destructive_element():
    """click(index) on a destructive-labelled element is returned as a tool result, not an exit.

    The agent receives the refusal, can then stop.  No click fires and no removal happens.
    """
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "Delete", "clickable": True, "in_dialog": False}
        ],
    }
    page = _FakePage([state])
    # Agent tries click, receives refusal as tool result, then stops.
    model = _make_model([
        {"action": "click", "index": 1, "reason": "click delete directly"},
        {"action": "stop", "reason": "refused, changing approach"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "stopped"
    assert page.clicks == []
    # The refusal is recorded in the transcript as a tool result, not a terminal exit.
    assert any("click_refused" in r.result for r in result.transcript)


# ---------------------------------------------------------------------------
# 2. request_commit refuses when consent_verifier raises
# ---------------------------------------------------------------------------
async def test_request_commit_refuses_on_token_mismatch():
    """ConsentViolationError from consent_verifier propagates out of run_deletion."""
    from backend.security.consent_guard import ConsentViolationError

    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#delete-btn",
            }
        ],
    }
    page = _FakePage([state])

    def _deny() -> None:
        raise ConsentViolationError("token mismatch")

    model = _make_model([{"action": "request_commit", "index": 1, "reason": "commit"}])

    with pytest.raises(ConsentViolationError):
        await run_deletion(
            page,
            target_id="POST1",
            target_url="https://example.com/p/POST1/",
            consent_verifier=_deny,
            model_caller=model,
        )
    assert page.clicks == []


# ---------------------------------------------------------------------------
# 3. request_commit refuses when post ID not in URL
# ---------------------------------------------------------------------------
async def test_request_commit_refuses_on_post_id_mismatch():
    """When current URL does not contain target_id, commit is refused; loop continues."""
    # Page URL is for a different post (OTHER1), target_id is POST1.
    state_wrong_url = {
        "url": "https://example.com/p/OTHER1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
            }
        ],
    }
    # After refusal, agent stops.
    page = _FakePage([state_wrong_url])
    model = _make_model([
        {"action": "request_commit", "index": 1, "reason": "commit"},
        {"action": "stop", "reason": "wrong url, cannot commit"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "stopped"
    assert page.clicks == []
    # First transcript entry records the commit refusal with post-ID mismatch.
    assert any("post_id_mismatch" in r.result for r in result.transcript)


# ---------------------------------------------------------------------------
# 4. request_commit refuses when element not inside a deletion confirmation dialog
# ---------------------------------------------------------------------------
async def test_request_commit_refuses_when_not_in_deletion_dialog():
    """Guard fails when there is no dialog context (dialog=None); loop continues to stop."""
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": False,
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([
        {"action": "request_commit", "index": 1, "reason": "commit"},
        {"action": "stop", "reason": "element not in dialog"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "stopped"
    assert page.clicks == []
    assert any("not_in_dialog" in r.result for r in result.transcript)


# ---------------------------------------------------------------------------
# 5. Happy path: agent commits exactly once
# ---------------------------------------------------------------------------
async def test_happy_path_commits_exactly_once():
    """Full flow: navigate → More options → deletion dialog → commit once → committed."""
    state_post = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "More options", "clickable": True, "in_dialog": False}
        ],
    }
    state_dialog = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
        "deleted": True,
    }
    page = _FakePage([state_post, state_dialog])
    model = _make_model([
        {"action": "click", "index": 1, "reason": "open menu"},
        {"action": "request_commit", "index": 1, "reason": "confirm"},
    ])

    consent_calls: list[int] = []

    def _allow() -> None:
        consent_calls.append(1)

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        consent_verifier=_allow,
        model_caller=model,
    )

    assert result.status == "committed"
    # request_commit is called exactly once (last click is the destructive Delete button).
    commit_records = [r for r in result.transcript if "commit" in r.tool]
    assert len(commit_records) == 1
    assert page.clicks[-1] == (1, "Delete")
    assert consent_calls == [1]


# ---------------------------------------------------------------------------
# 6. Cap hit records UNKNOWN (not FAILED)
# ---------------------------------------------------------------------------
async def test_step_limit_records_unknown_not_failed():
    """When step limit is reached, status is step_limit (never committed or stopped=failed)."""
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "More options", "clickable": True, "in_dialog": False}
        ],
    }
    page = _FakePage([state])
    # Model keeps clicking the same thing — never commits.
    model = _make_model([{"action": "scroll", "direction": "down", "reason": "looking"}])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        max_steps=3,
    )

    assert result.status == "step_limit"
    assert result.steps_taken == 3
    assert page.clicks == []


# ---------------------------------------------------------------------------
# 7–9. verify_deletion: removed / failed / unknown
# ---------------------------------------------------------------------------

class _RecheckPage:
    """Minimal page stub for verify_deletion tests."""

    def __init__(
        self,
        *,
        url: str = "https://example.com/p/POST1/",
        has_gone: bool = False,
        has_present: bool = False,
        unavailable_text: str = "",
        raise_on_observe: bool = False,
    ) -> None:
        self.url = url
        self._has_gone = has_gone
        self._has_present = has_present
        self._unavailable_text = unavailable_text
        self._raise_on_observe = raise_on_observe

    async def goto(self, url: str) -> None:
        self.url = url

    async def has_selector(self, selector: str) -> bool:
        if selector == "gone-sel":
            return self._has_gone
        if selector == "present-sel":
            return self._has_present
        return False

    async def observe_dom(self, **_kwargs) -> dict[str, Any]:
        if self._raise_on_observe:
            raise RuntimeError("network error")
        return {
            "url": self.url,
            "title": self._unavailable_text or "Post",
            "dialog": None,
            "elements": [],
        }


async def test_verify_deletion_removed_when_gone_selector_found():
    """verify_deletion returns 'removed' when a gone_selector is present."""
    page = _RecheckPage(has_gone=True)
    result = await verify_deletion(
        page,
        "https://example.com/p/POST1/",
        gone_selectors=("gone-sel",),
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "removed"


async def test_verify_deletion_failed_when_present_selector_found():
    """verify_deletion returns 'failed' when the post is still visible."""
    page = _RecheckPage(has_present=True)
    result = await verify_deletion(
        page,
        "https://example.com/p/POST1/",
        gone_selectors=("gone-sel",),
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "failed"


async def test_verify_deletion_unknown_when_cannot_determine():
    """verify_deletion returns 'unknown' when no selector matches and no markers found."""
    page = _RecheckPage()  # neither gone nor present
    result = await verify_deletion(
        page,
        "https://example.com/p/POST1/",
        gone_selectors=("gone-sel",),
        present_selectors=("present-sel",),
        unavailable_markers=("this page is unavailable",),
        max_retries=2,
        backoff_base=0.0,
    )
    assert result == "unknown"


async def test_verify_deletion_removed_via_unavailable_marker():
    """verify_deletion returns 'removed' when page text matches an unavailable_marker."""
    page = _RecheckPage(unavailable_text="Sorry, this page isn't available")
    result = await verify_deletion(
        page,
        "https://example.com/p/POST1/",
        unavailable_markers=("this page isn't available",),
        max_retries=1,
    )
    assert result == "removed"


# ---------------------------------------------------------------------------
# 10–11. Overlay tests
# ---------------------------------------------------------------------------

class _OverlayPage:
    """Fake page with dismiss_dialog support for overlay scenarios."""

    def __init__(self, states: list[dict[str, Any]], *, overlay_clears: bool = True) -> None:
        self._states = states
        self._idx = 0
        self._overlay_clears = overlay_clears
        self.clicks: list[tuple[int, str | None]] = []
        self.dismissals: int = 0

    def _current(self) -> dict[str, Any]:
        return self._states[min(self._idx, len(self._states) - 1)]

    async def observe_dom(self, **_kwargs) -> dict[str, Any]:
        return self._current()

    async def click_observed(self, index: int, element: Any = None) -> None:
        name = element.name if element is not None else None
        self.clicks.append((index, name))
        self._idx = min(self._idx + 1, len(self._states) - 1)

    async def dismiss_dialog(self) -> None:
        self.dismissals += 1
        if self._overlay_clears:
            self._idx = min(self._idx + 1, len(self._states) - 1)


async def test_overlay_dismissed_and_flow_commits():
    """Overlay present on page load; agent dismisses it, then reaches deletion dialog and commits."""
    state_overlay = {
        "url": "https://example.com/p/POST1/",
        "title": "Cookie consent",
        "dialog": {"heading": "We use cookies", "buttons": ["Accept"]},
        "elements": [
            {"role": "button", "name": "Accept", "clickable": True, "in_dialog": True}
        ],
    }
    state_post = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "More options", "clickable": True, "in_dialog": False}
        ],
    }
    state_dialog = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
        "deleted": True,
    }
    page = _OverlayPage([state_overlay, state_post, state_dialog], overlay_clears=True)
    model = _make_model([
        {"action": "dismiss_dialog", "reason": "dismiss cookie banner"},
        {"action": "click", "index": 1, "reason": "open menu"},
        {"action": "request_commit", "index": 1, "reason": "confirm"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "committed"
    assert page.dismissals == 1
    # The last click must be the destructive commit; earlier non-destructive clicks are allowed.
    assert page.clicks[-1] == (1, "Delete")


async def test_overlay_persists_records_blocked():
    """When overlay never clears after bounded dismissal attempts, agent stops and no click fires."""
    state_overlay = {
        "url": "https://example.com/p/POST1/",
        "title": "Overlay",
        "dialog": {"heading": "Subscribe to continue", "buttons": ["Subscribe"]},
        "elements": [
            {"role": "button", "name": "Subscribe", "clickable": True, "in_dialog": True}
        ],
    }
    # overlay_clears=False: dismiss_dialog never advances state.
    page = _OverlayPage([state_overlay], overlay_clears=False)
    model = _make_model([
        {"action": "dismiss_dialog", "reason": "try to dismiss"},
        {"action": "dismiss_dialog", "reason": "try again"},
        {"action": "dismiss_dialog", "reason": "try once more"},
        {"action": "stop", "reason": "blocked_by_overlay"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "stopped"
    assert "blocked_by_overlay" in result.reason
    assert page.clicks == []


async def test_transcript_has_one_entry_per_tool_call():
    """Transcript contains exactly one DeletionStepRecord per tool call made by the agent."""
    states = [
        {
            "url": "https://example.com/p/POST1/",
            "title": "Post",
            "dialog": None,
            "elements": [
                {"role": "button", "name": "More options", "clickable": True}
            ],
        },
        {
            "url": "https://example.com/p/POST1/",
            "title": "Confirm",
            "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
            "elements": [
                {
                    "role": "button",
                    "name": "Delete",
                    "clickable": True,
                    "in_dialog": True,
                    "selector": "#confirm-delete",
                }
            ],
        },
    ]
    page = _FakePage(states)
    actions = [
        {"action": "scroll", "direction": "down", "reason": "find menu"},
        {"action": "click", "index": 1, "reason": "open options"},
        {"action": "request_commit", "index": 1, "reason": "confirm"},
    ]
    model = _make_model(actions)

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "committed"
    assert len(result.transcript) == len(actions)
    assert all(isinstance(r, DeletionStepRecord) for r in result.transcript)
    assert [r.step for r in result.transcript] == [1, 2, 3]


# ---------------------------------------------------------------------------
# New guard checks: dialog context, selector presence, retry on refusal
# ---------------------------------------------------------------------------

async def test_commit_refused_when_dialog_context_empty():
    """Guard refuses with not_in_dialog when dialog=None, even if element.in_dialog=True."""
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([
        {"action": "request_commit", "index": 1, "reason": "attempt commit"},
        {"action": "stop", "reason": "guard refused"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "stopped"
    assert page.clicks == []
    assert any("not_in_dialog" in r.result for r in result.transcript)


async def test_commit_refused_when_element_has_no_selector():
    """Guard refuses with no_selector when element has no identifying selector."""
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                # selector intentionally absent (defaults to "")
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([
        {"action": "request_commit", "index": 1, "reason": "attempt commit"},
        {"action": "stop", "reason": "guard refused"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "stopped"
    assert page.clicks == []
    assert any("no_selector" in r.result for r in result.transcript)


async def test_commit_accepted_inside_matching_deletion_dialog():
    """Guard accepts commit only when dialog heading matches deletion and element has selector."""
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([{"action": "request_commit", "index": 1, "reason": "confirm delete"}])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "committed"
    assert page.clicks == [(1, "Delete")]


async def test_agent_retries_after_commit_refusal():
    """Agent receives not_in_dialog refusal, then opens the dialog and commits on retry."""
    # State 0: no confirmation dialog — agent calls request_commit and gets refused.
    state_no_dialog = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "More options", "clickable": True, "in_dialog": False},
        ],
    }
    # State 1: confirmation dialog open after clicking the menu.
    state_dialog = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state_no_dialog, state_dialog])
    model = _make_model([
        # Attempt 1: commit on wrong state — guard refuses (no dialog context).
        {"action": "request_commit", "index": 1, "reason": "try commit"},
        # Recover: click non-destructive element to open the confirmation dialog.
        {"action": "click", "index": 1, "reason": "open options menu"},
        # Attempt 2: commit inside actual confirmation dialog — guard passes.
        {"action": "request_commit", "index": 1, "reason": "confirm on dialog"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "committed"
    # First action was refused; last click is the destructive commit.
    assert any("not_in_dialog" in r.result for r in result.transcript)
    assert page.clicks[-1] == (1, "Delete")


# ---------------------------------------------------------------------------
# Dialog-aware click refusal: 5 new tests (Change 1 + Change 2)
# ---------------------------------------------------------------------------

async def test_click_allowed_on_delete_in_options_menu_overlay():
    """click('Delete') in an options-menu overlay is allowed when confirms_before_deleting=True.

    The menu overlay heading is 'Post options' — not a deletion confirmation — so the
    click only opens the confirmation dialog and does not delete anything.  After advancing
    to state 1 the agent stops; no guard fires.
    """
    state_menu = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": {"heading": "Post options", "buttons": ["Edit", "Delete"]},
        "elements": [
            {
                "role": "menuitem",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
            }
        ],
    }
    state_confirm = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state_menu, state_confirm])
    model = _make_model([
        {"action": "click", "index": 1, "reason": "choose Delete from menu"},
        {"action": "stop", "reason": "dialog is now open, will commit next turn"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        confirms_before_deleting=True,
    )

    # Click was allowed (menu item, not confirmation dialog) and state advanced.
    assert result.status == "stopped"
    assert page.clicks == [(1, "Delete")]
    assert not any("click_refused" in r.result for r in result.transcript)


async def test_click_refused_in_deletion_confirmation_dialog():
    """click('Delete') inside a deletion confirmation dialog returns commit_requires_commit_deletion.

    The refusal is a tool result, not a terminal exit.  The agent stops after receiving it.
    """
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([
        {"action": "click", "index": 1, "reason": "click the confirm button"},
        {"action": "stop", "reason": "must use request_commit"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        confirms_before_deleting=True,
    )

    assert result.status == "stopped"
    assert page.clicks == []
    assert any("commit_requires_commit_deletion" in r.result for r in result.transcript)


async def test_click_strictly_refused_without_confirms_property():
    """When confirms_before_deleting=False, clicking a destructive element in any context is refused.

    Even though the dialog heading is 'Post options' (not a deletion confirmation), the
    platform does not support a pre-delete confirmation flow, so the strict guard fires.
    """
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": {"heading": "Post options", "buttons": ["Edit", "Delete"]},
        "elements": [
            {
                "role": "menuitem",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([
        {"action": "click", "index": 1, "reason": "choose Delete from menu"},
        {"action": "stop", "reason": "refused, cannot proceed"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        # confirms_before_deleting defaults to False — strict refusal for all destructive elements
    )

    assert result.status == "stopped"
    assert page.clicks == []
    assert any("click_refused" in r.result for r in result.transcript)


async def test_full_sequence_menu_click_delete_dialog_commit():
    """Full two-step deletion: click Delete in options menu → confirmation dialog → commit.

    State 0: options-menu overlay ("Post options"), Delete menu item.
    State 1: deletion confirmation dialog ("Delete post?"), Delete confirm button with selector.
    Model: click(1) in menu (allowed) → request_commit(1) on confirm button (guard passes).
    """
    state_menu = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": {"heading": "Post options", "buttons": ["Edit", "Delete"]},
        "elements": [
            {
                "role": "menuitem",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
            }
        ],
    }
    state_confirm = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state_menu, state_confirm])
    model = _make_model([
        {"action": "click", "index": 1, "reason": "choose Delete from menu to open dialog"},
        {"action": "request_commit", "index": 1, "reason": "confirm deletion"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        confirms_before_deleting=True,
    )

    assert result.status == "committed"
    # Both clicks recorded: menu click (allowed) and commit click (guarded).
    assert page.clicks == [(1, "Delete"), (1, "Delete")]
    assert not any("click_refused" in r.result for r in result.transcript)


async def test_refusal_followed_by_successful_alternative():
    """Agent tries click() in the confirmation dialog, receives refusal, then uses request_commit.

    Demonstrates Change 2: refusal is a tool result that lets the agent adapt in the same run.
    """
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete", "Cancel"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([
        # First attempt: click() on the confirm button — refused with commit_requires_commit_deletion.
        {"action": "click", "index": 1, "reason": "click confirm button"},
        # Agent adapts: switches to request_commit — guard passes.
        {"action": "request_commit", "index": 1, "reason": "use request_commit instead"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        confirms_before_deleting=True,
    )

    assert result.status == "committed"
    # Only the commit click fired; the refused click() never touched the page.
    assert page.clicks == [(1, "Delete")]
    # Transcript: first record is the click refusal, second is the successful commit.
    assert any("commit_requires_commit_deletion" in r.result for r in result.transcript)
    commit_records = [r for r in result.transcript if r.result == "committed"]
    assert len(commit_records) == 1


# ---------------------------------------------------------------------------
# Item 1: single-vocabulary invariant
# ---------------------------------------------------------------------------

def test_prompt_actions_match_validator():
    """The action names the deletion prompt offers are exactly the set the validator accepts.

    This is the most important invariant: a name mismatch is what caused live runs to die
    with 'Unsupported action commit_deletion' while the model was doing exactly what the
    prompt asked.  Both must come from the same source (ACTION_VOCABULARY / CLOSED_ACTION_NAMES).
    """
    prompt = _build_deletion_prompt("tw-1", "https://x.com/alex/status/tw-1", "observation")
    allowed_line = next(
        (line for line in prompt.splitlines() if line.startswith("Allowed actions:")),
        "",
    )
    assert allowed_line, "Prompt must have an 'Allowed actions:' line"
    # Extract base action names (the part before the opening parenthesis).
    names_in_prompt = set(re.findall(r"\b(\w+)\(", allowed_line))
    assert names_in_prompt == CLOSED_ACTION_NAMES, (
        f"Prompt-only: {names_in_prompt - CLOSED_ACTION_NAMES}; "
        f"validator-only: {CLOSED_ACTION_NAMES - names_in_prompt}"
    )


# ---------------------------------------------------------------------------
# Item 2: deterministic overlay dismissal
# ---------------------------------------------------------------------------

class _NavFakePage(_FakePage):
    """_FakePage with goto() support so navigate() advances the state."""

    async def goto(self, url: str) -> None:
        self._idx = min(self._idx + 1, len(self._states) - 1)


async def test_auto_dismiss_clears_overlay_before_first_model_call():
    """'Not Now' overlay is auto-dismissed at run start before the model is ever called.

    The model script does NOT include a dismiss action — the overlay disappears without
    consuming a model step, and the model's first observation is the clean post page.
    """
    state_overlay = {
        "url": "https://example.com/p/POST1/",
        "title": "Turn on Notifications",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "Not Now", "clickable": True},
        ],
    }
    state_post = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "More options", "clickable": True, "in_dialog": False},
        ],
    }
    state_dialog = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    page = _FakePage([state_overlay, state_post, state_dialog])

    model_observations: list[str] = []

    async def model(prompt: str) -> str:
        model_observations.append(prompt)
        if len(model_observations) == 1:
            return json.dumps({"action": "click", "index": 1, "reason": "open menu"})
        return json.dumps({"action": "request_commit", "index": 1, "reason": "confirm"})

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "committed"
    # Auto-dismiss clicked "Not Now" before the first model call.
    assert page.clicks[0] == (1, "Not Now")
    # The model's first observation must NOT contain the overlay — it sees the clean post page.
    assert "Not Now" not in model_observations[0]
    assert "More options" in model_observations[0]


async def test_auto_dismiss_fires_after_navigate():
    """Overlay appearing after navigate() is auto-dismissed before the next model call."""
    state_initial = {
        "url": "https://example.com/",
        "title": "Home",
        "dialog": None,
        "elements": [],
    }
    state_overlay_after_nav = {
        "url": "https://example.com/p/POST1/",
        "title": "Turn on Notifications",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "Not Now", "clickable": True},
        ],
    }
    state_post = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "More options", "clickable": True, "in_dialog": False},
        ],
    }
    state_dialog = {
        "url": "https://example.com/p/POST1/",
        "title": "Confirm",
        "dialog": {"heading": "Delete post?", "buttons": ["Delete"]},
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": True,
                "selector": "#confirm-delete",
            }
        ],
    }
    # _NavFakePage: goto() advances the state index.
    page = _NavFakePage([state_initial, state_overlay_after_nav, state_post, state_dialog])

    model_observations: list[str] = []

    async def model(prompt: str) -> str:
        model_observations.append(prompt)
        if len(model_observations) == 1:
            return json.dumps({"action": "navigate", "url": "https://example.com/p/POST1/", "reason": "go to post"})
        if len(model_observations) == 2:
            return json.dumps({"action": "click", "index": 1, "reason": "open menu"})
        return json.dumps({"action": "request_commit", "index": 1, "reason": "confirm"})

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
    )

    assert result.status == "committed"
    # Auto-dismiss clicked "Not Now" after the navigate and before the second model call.
    assert any(name == "Not Now" for _, name in page.clicks)
    # The second model observation (after navigate + auto-dismiss) must not contain overlay.
    assert "Not Now" not in model_observations[1]
    assert "More options" in model_observations[1]


# ---------------------------------------------------------------------------
# Item 3: corrective retry on unusable action
# ---------------------------------------------------------------------------

async def test_invalid_action_gives_corrective_message_and_continues():
    """Two consecutive invalid actions produce corrective messages; the third (valid) succeeds."""
    call_count = 0

    async def model(_prompt: str) -> str:
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return '{"action": "unsupported_xyz", "reason": "bad"}'
        return '{"action": "stop", "reason": "done"}'

    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [],
    }
    page = _FakePage([state])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        max_steps=10,
    )

    assert result.status == "stopped"
    assert call_count == 3
    # Transcript has two invalid_action entries followed by the stop.
    invalid_records = [r for r in result.transcript if r.tool == "invalid_action"]
    assert len(invalid_records) == 2
    assert all("invalid_action" in r.result for r in invalid_records)
    assert all("unsupported_xyz" in r.result for r in invalid_records)


async def test_three_invalid_actions_exhaust_to_stopped():
    """Three consecutive invalid actions exhaust the retry budget and stop with a clear reason."""

    async def model(_prompt: str) -> str:
        return '{"action": "unsupported_xyz", "reason": "bad"}'

    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [],
    }
    page = _FakePage([state])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        max_steps=10,
    )

    assert result.status == "stopped"
    assert "invalid_action_exhausted" in result.reason
    # Exactly 3 steps taken (each bad action counts toward the cap).
    assert result.steps_taken == 3


async def test_repeated_commit_refusal_produces_action_not_available():
    """When request_commit is refused twice with the same index the second returns action_not_available.

    The state has no dialog, so the commit guard fails at check 3 with
    ``not_in_dialog:no_dialog_context`` on every attempt.
    First attempt → ``commit_refused:…``
    Second attempt with identical (request_commit, 1) key → ``action_not_available:repeated_commit_refusal…``
    """
    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {
                "role": "button",
                "name": "Delete",
                "clickable": True,
                "in_dialog": False,
                "selector": '[data-terminator-nav-idx="1"]',
            }
        ],
    }
    page = _FakePage([state])
    model = _make_model([
        {"action": "request_commit", "index": 1, "reason": "attempt 1"},
        {"action": "request_commit", "index": 1, "reason": "attempt 2"},
        {"action": "stop", "reason": "done"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        max_steps=10,
    )

    assert result.status == "stopped"
    assert page.clicks == [], "No destructive click should fire while guard is refusing"
    commit_records = [r for r in result.transcript if r.tool == "request_commit"]
    assert len(commit_records) == 2
    # First refusal is a plain commit_refused
    assert commit_records[0].result.startswith("commit_refused:")
    # Second refusal on the same index escalates to action_not_available
    assert "action_not_available:repeated_commit_refusal" in commit_records[1].result


async def test_overlay_after_click_is_dismissed_on_next_iteration():
    """An overlay appearing after a plain click() is auto-dismissed on the following iteration.

    Before the Item-5 fix, _needs_overlay_dismiss was only re-armed after navigate/open_post,
    so a pop-up that appeared after a click was never dismissed.  After the fix it is re-armed
    whenever tool_result == "clicked".
    """
    # State 0: post page, no overlay — model clicks "Options"
    state_0 = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "Options", "clickable": True, "in_dialog": False}
        ],
    }
    # State 1 (after click): overlay appeared with "Not Now" dismiss control
    state_1 = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [
            {"role": "button", "name": "Not Now", "clickable": True, "in_dialog": False}
        ],
    }
    # State 2 (after auto-dismiss): clean page — model stops
    state_2 = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [],
    }
    page = _FakePage([state_0, state_1, state_2])
    model = _make_model([
        {"action": "click", "index": 1, "reason": "open options"},
        {"action": "stop", "reason": "done"},
    ])

    result = await run_deletion(
        page,
        target_id="POST1",
        target_url="https://example.com/p/POST1/",
        model_caller=model,
        max_steps=10,
        confirms_before_deleting=True,
    )

    assert result.status == "stopped"
    clicked_names = [name for _, name in page.clicks]
    assert "Not Now" in clicked_names, (
        "auto_dismiss_overlay should have clicked 'Not Now' after the click action"
    )

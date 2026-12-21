"""Tests for agents/shared/orchestration/deletion_agent.py."""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from unittest.mock import MagicMock, patch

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


async def test_verify_deletion_unverified_when_cannot_determine():
    """verify_deletion returns 'unverified' when no selector matches and no markers found."""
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
    assert result == "unverified"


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


# ---------------------------------------------------------------------------
# Profile-redirect removal signal (Instagram) + settings wiring
# ---------------------------------------------------------------------------

class _ProfileRedirectPage:
    """Page stub where the first goto redirects to a profile or other URL.

    Simulates Instagram: navigating to a deleted post's permalink lands on /username/.

    Navigation sequence:
    - goto 1 (target_url): → ``first_visit_url``  (profile redirect)
    - goto 2 (target_url): → ``second_visit_url`` (second chance; default = first_visit_url)
    - goto 3+ (profile):   → ``first_visit_url``  (profile grid check)

    ``has_present_on_second`` activates present-sel on goto 2.
    ``grid_has_items``  controls whether a[href*="/p/"] or a[href*="/reel/"] resolves on goto 3+.
    ``shortcode_in_grid`` controls whether the shortcode href check resolves on goto 3+.
    """

    def __init__(
        self,
        *,
        post_url: str = "https://www.instagram.com/username/p/POST123/",
        first_visit_url: str = "https://www.instagram.com/username/",
        second_visit_url: str | None = None,
        has_present_on_second: bool = False,
        grid_has_items: bool = True,
        shortcode_in_grid: bool = False,
    ) -> None:
        self.url = post_url
        self._first_visit_url = first_visit_url
        self._second_visit_url = (
            second_visit_url if second_visit_url is not None else first_visit_url
        )
        self._has_present_on_second = has_present_on_second
        self._grid_has_items = grid_has_items
        self._shortcode_in_grid = shortcode_in_grid
        self._goto_count = 0

    async def goto(self, url: str) -> None:
        self._goto_count += 1
        if self._goto_count == 1:
            self.url = self._first_visit_url
        elif self._goto_count == 2:
            self.url = self._second_visit_url
        else:
            # 3rd+ goto = profile grid check
            self.url = self._first_visit_url

    async def has_selector(self, selector: str) -> bool:
        # Grid selectors are no longer routed through has_selector — only present-sel still is.
        if selector == "present-sel":
            return self._has_present_on_second and self._goto_count == 2
        return False

    async def evaluate(self, expression: str) -> list[str]:
        """Return post-path anchor hrefs visible on the profile page (goto 3+)."""
        if self._goto_count < 3:
            return []
        hrefs: list[str] = []
        if self._grid_has_items:
            hrefs.append("/username/p/OTHER_ABC/")  # a generic grid tile
        if self._shortcode_in_grid:
            hrefs.append("/username/p/POST123/")  # the target post's href
        return hrefs

    async def observe_dom(self, **_kwargs) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": "Instagram",
            "dialog": None,
            "elements": [],
        }


async def test_verify_deletion_profile_redirect_shortcode_absent_returns_removed():
    """Profile redirect, populated grid, shortcode absent → 'removed'.

    Satisfies all three evidence requirements: (1) both navigations fail to serve the post,
    (2) the profile grid rendered at least one item, (3) the shortcode is not in the grid.
    """
    page = _ProfileRedirectPage(grid_has_items=True, shortcode_in_grid=False)
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "removed"


async def test_verify_deletion_profile_redirect_shortcode_in_grid_returns_failed():
    """Profile redirect but shortcode still present in profile grid → 'failed'.

    Post appeared to be removed (redirect), but the grid check shows the shortcode still
    exists on the profile; that is conclusive evidence the post was not deleted.
    """
    page = _ProfileRedirectPage(grid_has_items=True, shortcode_in_grid=True)
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "failed"


async def test_verify_deletion_profile_redirect_empty_grid_returns_unverified():
    """Profile redirect but grid empty or unrendered → 'unverified'.

    Without a populated grid we cannot distinguish a successful deletion from a soft block
    that blocked the entire profile; evidence is insufficient.
    """
    page = _ProfileRedirectPage(grid_has_items=False, shortcode_in_grid=False)
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
        grid_poll_timeout=0.0,
        grid_poll_interval=0.0,
    )
    assert result == "unverified"


async def test_verify_deletion_no_redirect_present_selector_returns_failed():
    """Permalink serves the live post (present_selector fires) → 'failed'.

    Existing checks run before profile-redirect logic; this confirms they are not disrupted.
    """
    page = _RecheckPage(has_present=True)
    result = await verify_deletion(
        page,
        "https://example.com/p/POST1/",
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "failed"


async def test_verify_deletion_profile_redirect_login_wall_returns_unverified():
    """Navigation lands on a login wall → 'unverified'.

    Instagram sometimes redirects to a login page (soft session expiry).  The login_wall
    guard fires immediately, returning 'unverified' (evidence is inconclusive).
    """
    page = _ProfileRedirectPage(
        post_url="https://www.instagram.com/username/p/POST123/",
        first_visit_url=(
            "https://www.instagram.com/accounts/login/"
            "?next=%2Fusername%2Fp%2FPOST123%2F"
        ),
    )
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        max_retries=1,
    )
    assert result == "unverified"


async def test_verify_deletion_profile_redirect_second_serves_post_returns_failed():
    """First navigation → author profile; second navigation → live post → 'failed'.

    If the second navigation successfully loads the post (present_selector matches),
    the post is still live and the result must be 'failed', not 'removed'.
    """
    page = _ProfileRedirectPage(
        post_url="https://www.instagram.com/username/p/POST123/",
        first_visit_url="https://www.instagram.com/username/",
        second_visit_url="https://www.instagram.com/username/p/POST123/",
        has_present_on_second=True,
    )
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "failed"


async def test_verify_deletion_three_outcome_buckets():
    """removed / failed / unverified land in separate counters; none cross-increments.

    Runs one scenario for each outcome and asserts that:
    - confirmed_removed counts only 'removed' results
    - unverified_count counts only 'unverified' results
    - failed_count counts only 'failed' results
    - unverified never increments Confirmed Removed or Failed
    """
    # Scenario 1 — removed: redirect, healthy grid, shortcode absent
    removed_page = _ProfileRedirectPage(grid_has_items=True, shortcode_in_grid=False)
    r_removed = await verify_deletion(
        removed_page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
    )

    # Scenario 2 — failed: post still present (present_selector fires)
    failed_page = _RecheckPage(has_present=True)
    r_failed = await verify_deletion(
        failed_page,
        "https://example.com/p/POST1/",
        present_selectors=("present-sel",),
        max_retries=1,
    )

    # Scenario 3 — unverified: redirect, grid empty (insufficient evidence)
    unverified_page = _ProfileRedirectPage(grid_has_items=False, shortcode_in_grid=False)
    r_unverified = await verify_deletion(
        unverified_page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
        grid_poll_timeout=0.0,
        grid_poll_interval=0.0,
    )

    all_results = [r_removed, r_failed, r_unverified]
    confirmed_removed = all_results.count("removed")
    unverified_count = all_results.count("unverified")
    failed_count = all_results.count("failed")

    # Each state lands in exactly its own bucket.
    assert confirmed_removed == 1, f"confirmed_removed={confirmed_removed}, expected 1"
    assert unverified_count == 1, f"unverified_count={unverified_count}, expected 1"
    assert failed_count == 1, f"failed_count={failed_count}, expected 1"

    # Cross-increment guard: unverified must not appear in removed or failed buckets.
    assert all_results.count("removed") + all_results.count("unverified") + all_results.count("failed") == len(all_results)
    assert [r_unverified].count("removed") == 0, "unverified must not increment Confirmed Removed"
    assert [r_unverified].count("failed") == 0, "unverified must not increment Failed"


async def test_run_deletion_logs_configured_max_steps_and_wall_clock(caplog: pytest.LogCaptureFixture):
    """max_steps and wall_clock_seconds in the DELETION_AGENT start log match settings values.

    Verifies the settings-resolution path: when run_deletion() is called without
    explicit limits it reads deletion_max_steps / deletion_max_wall_clock_seconds from
    settings and logs those values, not the code-level defaults.
    """
    mock_cfg = MagicMock()
    mock_cfg.deletion_max_steps = 15
    mock_cfg.deletion_max_wall_clock_seconds = 300.0

    state = {
        "url": "https://example.com/p/POST1/",
        "title": "Post",
        "dialog": None,
        "elements": [],
    }
    page = _FakePage([state])

    async def model(_prompt: str) -> str:
        return '{"action": "stop", "reason": "done"}'

    with (
        patch("agents.shared.orchestration.deletion_agent.get_settings", return_value=mock_cfg),
        caplog.at_level(logging.INFO, logger="agents.shared.orchestration.deletion_agent"),
    ):
        await run_deletion(
            page,
            target_id="POST1",
            target_url="https://example.com/p/POST1/",
            model_caller=model,
        )

    start_logs = [r for r in caplog.records if "DELETION_AGENT" in r.message]
    assert start_logs, "Expected DELETION_AGENT start log"
    msg = start_logs[0].message
    assert "max_steps=15" in msg, f"Expected max_steps=15 in log, got: {msg}"
    assert "max_wall_clock_seconds=300" in msg, f"Expected max_wall_clock_seconds=300 in log, got: {msg}"


# ---------------------------------------------------------------------------
# Change 1 — DOM query for grid health (five-anchor variants)
# ---------------------------------------------------------------------------

class _EvaluatePage(_ProfileRedirectPage):
    """Extends _ProfileRedirectPage to return an explicit href list from evaluate()."""

    def __init__(self, *, hrefs_on_profile: list[str], **kwargs) -> None:
        super().__init__(**kwargs)
        self._hrefs_on_profile = hrefs_on_profile

    async def evaluate(self, expression: str) -> list[str]:
        """Only return hrefs when on the profile page (goto 3+)."""
        if self._goto_count < 3:
            return []
        return list(self._hrefs_on_profile)


async def test_dom_query_five_anchors_shortcode_absent_returns_removed():
    """DOM query returns 5 post anchors, all different from the shortcode → 'removed'.

    Specifically tests that a populated grid with no matching shortcode returns 'removed',
    regardless of whether those anchors have accessible names (they typically don't on Instagram).
    """
    hrefs = [
        "/username/p/AAAA/",
        "/username/p/BBBB/",
        "/username/reel/CCCC/",
        "/username/reel/DDDD/",
        "/username/p/EEEE/",
        # POST123 is intentionally absent
    ]
    page = _EvaluatePage(
        post_url="https://www.instagram.com/username/p/POST123/",
        first_visit_url="https://www.instagram.com/username/",
        hrefs_on_profile=hrefs,
    )
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "removed"


async def test_dom_query_shortcode_present_in_hrefs_returns_failed():
    """DOM query returns anchors that include the target shortcode → 'failed'."""
    hrefs = [
        "/username/p/OTHER_POST/",
        "/username/p/POST123/",  # target shortcode present in grid
    ]
    page = _EvaluatePage(
        post_url="https://www.instagram.com/username/p/POST123/",
        first_visit_url="https://www.instagram.com/username/",
        hrefs_on_profile=hrefs,
    )
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
    )
    assert result == "failed"


async def test_dom_query_zero_anchors_returns_unverified():
    """DOM query returns zero anchors (grid did not render) → 'unverified'."""
    page = _EvaluatePage(
        post_url="https://www.instagram.com/username/p/POST123/",
        first_visit_url="https://www.instagram.com/username/",
        hrefs_on_profile=[],  # empty grid
    )
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
        grid_poll_timeout=0.0,
        grid_poll_interval=0.0,
    )
    assert result == "unverified"


# ---------------------------------------------------------------------------
# Change 2 — verify_deletion emits a structured log line for every outcome
# ---------------------------------------------------------------------------

async def test_verify_deletion_logs_removed_outcome(caplog: pytest.LogCaptureFixture):
    """verify_deletion emits one INFO log line naming outcome=removed and the branch reached."""
    page = _ProfileRedirectPage(grid_has_items=True, shortcode_in_grid=False)
    with caplog.at_level(logging.INFO, logger="agents.shared.orchestration.deletion_agent"):
        result = await verify_deletion(
            page,
            "https://www.instagram.com/username/p/POST123/",
            present_selectors=("present-sel",),
            max_retries=1,
        )
    assert result == "removed"
    outcome_logs = [r for r in caplog.records if "verify_deletion outcome=" in r.message]
    assert len(outcome_logs) == 1, f"Expected exactly 1 outcome log, got {len(outcome_logs)}"
    msg = outcome_logs[0].message
    assert "outcome=removed" in msg
    assert "branch=redirect_shortcode_absent" in msg
    assert outcome_logs[0].levelname == "INFO"


async def test_verify_deletion_logs_failed_outcome(caplog: pytest.LogCaptureFixture):
    """verify_deletion emits one INFO log line naming outcome=failed and the branch reached."""
    page = _RecheckPage(has_present=True)
    with caplog.at_level(logging.INFO, logger="agents.shared.orchestration.deletion_agent"):
        result = await verify_deletion(
            page,
            "https://example.com/p/POST1/",
            present_selectors=("present-sel",),
            max_retries=1,
        )
    assert result == "failed"
    outcome_logs = [r for r in caplog.records if "verify_deletion outcome=" in r.message]
    assert len(outcome_logs) == 1
    msg = outcome_logs[0].message
    assert "outcome=failed" in msg
    assert "branch=present_selector" in msg
    assert outcome_logs[0].levelname == "INFO"


async def test_verify_deletion_logs_unverified_outcome_as_warning(caplog: pytest.LogCaptureFixture):
    """verify_deletion emits one WARNING log line naming outcome=unverified."""
    page = _ProfileRedirectPage(grid_has_items=False, shortcode_in_grid=False)
    with caplog.at_level(logging.WARNING, logger="agents.shared.orchestration.deletion_agent"):
        result = await verify_deletion(
            page,
            "https://www.instagram.com/username/p/POST123/",
            present_selectors=("present-sel",),
            max_retries=1,
            grid_poll_timeout=0.0,
            grid_poll_interval=0.0,
        )
    assert result == "unverified"
    outcome_logs = [r for r in caplog.records if "verify_deletion outcome=" in r.message]
    assert len(outcome_logs) == 1
    msg = outcome_logs[0].message
    assert "outcome=unverified" in msg
    assert outcome_logs[0].levelname == "WARNING"


async def test_verify_deletion_log_includes_anchor_count_and_shortcode_found(
    caplog: pytest.LogCaptureFixture,
):
    """Log line in the redirect path names the anchor count and whether shortcode was found."""
    page = _ProfileRedirectPage(grid_has_items=True, shortcode_in_grid=True)
    with caplog.at_level(logging.INFO, logger="agents.shared.orchestration.deletion_agent"):
        result = await verify_deletion(
            page,
            "https://www.instagram.com/username/p/POST123/",
            present_selectors=("present-sel",),
            max_retries=1,
        )
    assert result == "failed"
    outcome_logs = [r for r in caplog.records if "verify_deletion outcome=" in r.message]
    assert len(outcome_logs) == 1
    msg = outcome_logs[0].message
    # anchor_count must be present and > 0
    assert "anchor_count=" in msg
    assert "anchor_count=-1" not in msg  # -1 is the "not checked" sentinel
    assert "shortcode_found=True" in msg


# ---------------------------------------------------------------------------
# Grid render-wait polling (Change: _poll_post_anchor_hrefs)
# ---------------------------------------------------------------------------


class _GridPollPage(_EvaluatePage):
    """Like _EvaluatePage but returns [] for the first N evaluate() calls after goto 3+.

    Simulates a grid that starts empty (DOM not yet painted) and renders after a few polls.
    ``empty_evaluate_calls`` controls how many calls return [] before the hrefs appear.
    """

    def __init__(self, *, empty_evaluate_calls: int = 0, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._empty_evaluate_calls = empty_evaluate_calls
        self._evaluate_call_count = 0

    async def evaluate(self, expression: str) -> list[str]:
        if self._goto_count < 3:
            return []
        self._evaluate_call_count += 1
        if self._evaluate_call_count <= self._empty_evaluate_calls:
            return []
        return list(self._hrefs_on_profile)


async def test_grid_poll_zero_twice_then_five_returns_removed():
    """Polling retries when the grid is initially empty; returns 'removed' once grid renders.

    evaluate() returns [] on the first two calls (simulating render latency), then returns
    5 post anchors without the target shortcode.  Polling must stop at the first non-empty
    result and use that snapshot for the shortcode comparison.
    """
    hrefs = [
        "/username/p/AAAA/",
        "/username/p/BBBB/",
        "/username/reel/CCCC/",
        "/username/reel/DDDD/",
        "/username/p/EEEE/",
        # POST123 intentionally absent
    ]
    page = _GridPollPage(
        post_url="https://www.instagram.com/username/p/POST123/",
        first_visit_url="https://www.instagram.com/username/",
        hrefs_on_profile=hrefs,
        empty_evaluate_calls=2,
    )
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
        grid_poll_timeout=100.0,
        grid_poll_interval=0.0,  # no real sleep — fast in tests
    )
    assert result == "removed"
    # Polling called evaluate exactly 3 times: 2 empty + 1 populated.
    assert page._evaluate_call_count == 3


async def test_grid_poll_always_empty_returns_unverified():
    """Polling timeout returns 'unverified' when the grid never renders.

    evaluate() always returns [] — the polling loop exhausts the timeout and returns
    'unverified' with branch=redirect_grid_empty.
    """
    page = _GridPollPage(
        post_url="https://www.instagram.com/username/p/POST123/",
        first_visit_url="https://www.instagram.com/username/",
        hrefs_on_profile=[],
        empty_evaluate_calls=999,  # always empty within the timeout
    )
    result = await verify_deletion(
        page,
        "https://www.instagram.com/username/p/POST123/",
        present_selectors=("present-sel",),
        max_retries=1,
        grid_poll_timeout=0.0,   # expire immediately after first empty result
        grid_poll_interval=0.0,
    )
    assert result == "unverified"

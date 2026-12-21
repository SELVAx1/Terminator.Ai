"""Agent-driven browser deletion loop with 5-check atomic commit guard.

Replaces the hardcoded connector deletion flow with a closed-action-vocabulary
agent loop. The agent navigates to the target post, opens its options menu, and
calls ``request_commit(index)`` once the confirmation dialog is ready.

``request_commit`` is guarded by five sequential checks before any click:

1. Consent token is valid and covers this item_id (consent_verifier called here;
   any exception, including ``ConsentViolationError``, propagates immediately).
2. The post identifier extracted from current URL matches the approved target ID.
3. Dialog context is non-empty and its heading matches a deletion confirmation.
4. Element has a non-empty identifying selector (page can locate it unambiguously).
5. Element is inside the dialog (``in_dialog=True``) with a destructive accessible name.

Cap hits (step_limit, time_limit) are UNKNOWN: they never become FAILED or removed.
Verification runs outside this loop in the caller (connector).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

from agents.shared.orchestration.llm_adapter import run_live_advisory
from agents.shared.orchestration.navigation_agent import (
    ACTION_VOCABULARY,
    DestructiveActionRefused,
    LoginNavigateRefused,
    ModelCaller,
    Observation,
    ObservedElement,
    act,
    auto_dismiss_overlay,
    observe,
    parse_action_json,
)
from backend.config import get_settings
from backend.security.sanitization import sanitize_challenge_url

logger = logging.getLogger(__name__)

DEFAULT_MAX_STEPS = 30
DEFAULT_MAX_WALL_CLOCK_SECONDS = 600.0
MAX_INVALID_ACTION_RETRIES = 3

_DESTRUCTIVE_NAME_RE = re.compile(r"\b(?:delete|remove|discard|confirm)\b", re.IGNORECASE)
_PERMALINK_RE = re.compile(r"/(?:status|p|reel|tv|posts|comments)/([A-Za-z0-9_-]+)")
# Matches /username/p/…, /username/reel/…, etc. — group 1 is the account username.
_PROFILE_POST_PATH_RE = re.compile(
    r"^/([^/]+)/(?:p|reel|tv|posts|status|comments)/", re.IGNORECASE
)

DeletionStatus = Literal[
    "committed",
    "stopped",
    "step_limit",
    "time_limit",
    "challenge",
    "login_wall",
    "refused",
]


@dataclass
class DeletionStepRecord:
    step: int
    reasoning: str
    tool: str
    arguments: dict[str, Any]
    result: str
    screenshot_ref: str | None = None


@dataclass
class DeletionAgentResult:
    status: DeletionStatus
    steps_taken: int
    reason: str
    transcript: list[DeletionStepRecord] = field(default_factory=list)
    last_observation: str = ""


def _is_destructive_name(name: str) -> bool:
    return bool(name and _DESTRUCTIVE_NAME_RE.search(name))


def _lookup_element(observation: Observation | None, index: int | None) -> ObservedElement | None:
    if observation is None or index is None:
        return None
    for el in observation.elements:
        if el.index == index:
            return el
    return None


def _extract_post_id(url: str) -> str | None:
    """Extract the platform-native post identifier from a URL using path segment matching."""
    m = _PERMALINK_RE.search(url or "")
    return m.group(1) if m else None


def _deletion_commit_guard(
    *,
    element: ObservedElement | None,
    observation_dialog: dict[str, Any] | None,
    target_url: str,
    current_url: str,
    consent_verifier: Callable[[], None] | None,
) -> tuple[bool, str]:
    """5-check guard for commit_deletion; consent exceptions propagate immediately.

    1. Consent valid and covers item (re-raises all exceptions from consent_verifier).
    2. Post identifier extracted from current URL matches the approved target ID.
       Tolerates query params, trailing slashes, and /p/ vs /reel/ redirects.
    3. Dialog context is non-empty and its heading matches a deletion confirmation.
       Prevents accepting clicks inside option-menu overlays whose role="dialog".
    4. Element has a non-empty identifying selector (page can locate it unambiguously).
    5. Element is inside the dialog (in_dialog=True) with a destructive accessible name.
    """
    # Check 1: Consent — let ConsentViolationError and all exceptions propagate.
    if consent_verifier is not None:
        consent_verifier()

    # Check 2: Post identifier on current page matches the approved target.
    if target_url:
        expected_id = _extract_post_id(target_url)
        actual_id = _extract_post_id(current_url)
        if expected_id and actual_id:
            if expected_id != actual_id:
                return False, f"post_id_mismatch: got '{actual_id}', expected '{expected_id}'"
        elif expected_id and (target_url).rstrip("/").lower() != (current_url or "").rstrip("/").lower():
            # Target has an extractable ID but current URL has none — fall back to normalization.
            safe_cur = sanitize_challenge_url(current_url)
            safe_tgt = sanitize_challenge_url(target_url)
            return False, f"post_id_mismatch: '{safe_cur}' does not match target '{safe_tgt}'"
        # If neither URL has an extractable path ID, skip this check.

    # Check 3: Dialog context is non-empty and matches a deletion confirmation.
    # An options-menu overlay may carry role="dialog" and mark its items as in_dialog=True,
    # so checking in_dialog alone is insufficient — the dialog's own heading must confirm deletion.
    if not observation_dialog:
        return False, "not_in_dialog:no_dialog_context"
    dialog_heading = str(observation_dialog.get("heading") or "")
    if not _is_destructive_name(dialog_heading):
        return False, f"not_in_dialog:dialog heading '{dialog_heading}' is not a deletion confirmation"

    # Check 4: Element exists and has an unambiguous selector.
    if element is None:
        return False, "not_in_dialog:element_not_found"
    if not (element.selector or "").strip():
        return False, f"no_selector:element '{element.name}' (index={element.index}) has no selector"

    # Check 5: Element is inside the dialog with a destructive accessible name.
    if not element.in_dialog:
        return (
            False,
            f"not_in_dialog:element '{element.name}' (index={element.index}) is not in a dialog",
        )
    if not _is_destructive_name(element.name):
        return (
            False,
            f"not_in_dialog:element '{element.name}' does not match a destructive label",
        )
    return True, ""


def _build_deletion_prompt(
    target_id: str,
    target_url: str,
    observation_text: str,
    *,
    last_tool_result: str | None = None,
) -> str:
    vocab = ", ".join(ACTION_VOCABULARY)
    rules = (
        "- Navigate to the post page before opening any menu.\n"
        "- Use click() to choose Delete from the post options menu; "
        "this only opens a confirmation dialog — it does NOT delete the post.\n"
        "- Call request_commit() ONLY on the confirm button inside that confirmation dialog, "
        "not on the Delete menu item itself.\n"
        "- After clicking Delete in the options menu, observe_page() shows the confirmation dialog. "
        "Only then call request_commit() on the confirm button inside that dialog.\n"
        "- Never click any element labelled delete, remove, discard or confirm outside request_commit.\n"
        "- If a dialog, overlay, cookie banner or interstitial is blocking, dismiss_dialog() first.\n"
        "- If request_commit is refused, read the reason and re-observe before retrying.\n"
        "- If you cannot reach the deletion dialog, stop and report what blocked you."
    )
    tool_result_line = f"\nLast tool result: {last_tool_result}\n" if last_tool_result else ""
    return (
        "You are operating a logged-in browser session on behalf of the account owner.\n"
        f"Goal: Remove post with identifier '{target_id}' at URL: {target_url}.\n"
        "Deletion is a two-step sequence: (1) click() to choose Delete from the options menu "
        "(opens a confirmation dialog), then (2) request_commit() on the confirm button inside "
        "that dialog. request_commit on the Delete menu item will be refused.\n\n"
        f"Allowed actions: {vocab}\n\n"
        "Rules:\n"
        f"{rules}\n\n"
        "Current observation:\n"
        f"{observation_text}"
        f"{tool_result_line}\n"
        "Respond with exactly ONE JSON object and no other text:\n"
        '{"action": "<name>", "index": <int|null>, "url": <str|null>, '
        '"direction": <"up"|"down"|null>, "reason": "<brief reason>"}'
    )


async def _default_deletion_model_caller(prompt: str) -> str:
    from backend.schemas.domain import AgentFramework

    settings = get_settings()
    framework = AgentFramework(settings.agent_framework)
    deletion_model = getattr(settings, "deletion_model", "")
    model_name = deletion_model or (
        settings.adk_default_model
        if framework == AgentFramework.GOOGLE_ADK
        else settings.azure_foundry_model_deployment
    )
    res = await run_live_advisory(
        framework=framework,
        model_name=model_name,
        system_instruction="Return strictly one JSON deletion action matching the requested schema.",
        prompt=prompt,
        settings=settings,
    )
    return res.text


async def run_deletion(
    page: Any,
    *,
    target_id: str,
    target_url: str,
    consent_verifier: Callable[[], None] | None = None,
    model_caller: ModelCaller | None = None,
    max_steps: int = DEFAULT_MAX_STEPS,
    max_wall_clock_seconds: float = DEFAULT_MAX_WALL_CLOCK_SECONDS,
    confirms_before_deleting: bool = False,
) -> DeletionAgentResult:
    """Agent loop for single-item browser deletion; commit is guarded by 5 checks.

    Cap hits (step_limit, time_limit) are UNKNOWN — never FAILED or removed.
    Verification of post absence runs in the caller after ``committed`` is returned.

    ``confirms_before_deleting`` is forwarded to ``act()``: when True (Instagram, Twitter)
    clicking a destructive-named menu item that is NOT inside the deletion confirmation
    dialog is allowed because the click only opens the dialog. When False (default), every
    click on a destructive element is refused — route everything through commit_deletion.

    A ``DestructiveActionRefused`` from ``click()`` is returned to the model as a tool result
    so the agent can try a different approach; it no longer terminates the run. If the agent
    repeats the same refused action (action+index) a second consecutive time the loop
    instead feeds back ``action_not_available:repeated_refusal`` and resets the guard.
    Both count toward the step cap; a stubborn agent still terminates as ``step_limit``.
    """
    # Resolve runtime limits from settings when caller relies on code defaults.
    _cfg = get_settings()
    if max_steps == DEFAULT_MAX_STEPS:
        max_steps = int(getattr(_cfg, "deletion_max_steps", DEFAULT_MAX_STEPS))
    if max_wall_clock_seconds == DEFAULT_MAX_WALL_CLOCK_SECONDS:
        max_wall_clock_seconds = float(getattr(_cfg, "deletion_max_wall_clock_seconds", DEFAULT_MAX_WALL_CLOCK_SECONDS))

    logger.info(
        "DELETION_AGENT item_id=%s target_url=%s max_steps=%d max_wall_clock_seconds=%.0f",
        target_id,
        sanitize_challenge_url(target_url),
        max_steps,
        max_wall_clock_seconds,
    )
    caller = model_caller or _default_deletion_model_caller
    transcript: list[DeletionStepRecord] = []
    last_obs_text = ""
    last_tool_result: str | None = None
    steps_taken = 0
    t_start = time.monotonic()
    # Tracks the most recently refused (action, index) pair to detect back-to-back repeats.
    last_refused_key: tuple[str, int | None] | None = None
    # Consecutive invalid-action count; reset on any successful parse.
    _invalid_action_retries = 0
    # Overlay dismissal: fire at start of run and after every navigation action.
    _needs_overlay_dismiss = True

    for _step in range(max(1, max_steps)):
        # Wall-clock budget check.
        if time.monotonic() - t_start >= max_wall_clock_seconds:
            reason = f"Exceeded wall-clock budget ({max_wall_clock_seconds:.0f}s)."
            logger.info("del_agent_exit status=time_limit steps=%d reason=%r", steps_taken, reason)
            return DeletionAgentResult(
                status="time_limit",
                steps_taken=steps_taken,
                reason=reason,
                transcript=transcript,
                last_observation=last_obs_text,
            )

        if _needs_overlay_dismiss:
            _dismissed = await auto_dismiss_overlay(page)
            if _dismissed:
                logger.info("del_agent_auto_dismiss_overlay step=%d", _step)
            _needs_overlay_dismiss = False

        obs = await observe(page)
        last_obs_text = obs.text

        if obs.challenge:
            reason = f"Challenge detected ({obs.challenge_reason or 'checkpoint'}); stopping deletion."
            logger.info("del_agent_exit status=challenge steps=%d", steps_taken)
            return DeletionAgentResult(
                status="challenge",
                steps_taken=steps_taken,
                reason=reason,
                transcript=transcript,
                last_observation=obs.text,
            )

        if obs.login_wall:
            reason = "Login wall detected; stopping deletion."
            logger.info("del_agent_exit status=login_wall steps=%d", steps_taken)
            return DeletionAgentResult(
                status="login_wall",
                steps_taken=steps_taken,
                reason=reason,
                transcript=transcript,
                last_observation=obs.text,
            )

        try:
            raw_reply = await caller(
                _build_deletion_prompt(
                    target_id, target_url, obs.text, last_tool_result=last_tool_result
                )
            )
        except Exception as exc:  # noqa: BLE001
            reason = f"Deletion model call failed ({type(exc).__name__}: {exc})."
            logger.info("del_agent_exit status=stopped steps=%d reason=%r", steps_taken, reason)
            return DeletionAgentResult(
                status="stopped",
                steps_taken=steps_taken,
                reason=reason,
                transcript=transcript,
                last_observation=obs.text,
            )

        # Extract action name for logging and corrective messages.
        try:
            _raw_data = json.loads((raw_reply or "").strip())
            _raw_action = str(_raw_data.get("action") or "").strip().lower() if isinstance(_raw_data, dict) else ""
            _raw_reason = str(_raw_data.get("reason") or "").strip() if isinstance(_raw_data, dict) else ""
        except Exception:  # noqa: BLE001
            _raw_action = ""
            _raw_reason = ""

        steps_taken += 1
        last_tool_result = None

        try:
            action = parse_action_json(raw_reply)
            _invalid_action_retries = 0
        except Exception as exc:  # noqa: BLE001
            _invalid_action_retries += 1
            logger.warning(
                "del_agent_invalid_action retry=%d/%d raw=%r exc=%s",
                _invalid_action_retries,
                MAX_INVALID_ACTION_RETRIES,
                (raw_reply or "")[:200],
                exc,
            )
            if _invalid_action_retries >= MAX_INVALID_ACTION_RETRIES:
                reason = (
                    f"invalid_action_exhausted: {_invalid_action_retries} consecutive invalid "
                    f"actions. Last error: {exc}"
                )
                logger.info("del_agent_exit status=stopped steps=%d reason=%r", steps_taken, reason)
                return DeletionAgentResult(
                    status="stopped",
                    steps_taken=steps_taken,
                    reason=reason,
                    transcript=transcript,
                    last_observation=obs.text,
                )
            valid_actions = ", ".join(ACTION_VOCABULARY)
            corrective = (
                f"invalid_action: '{_raw_action or (raw_reply or '')[:30]}' is not in the allowed "
                f"vocabulary. Allowed: {valid_actions}. "
                "Respond with exactly ONE JSON object."
            )
            record = DeletionStepRecord(
                step=steps_taken,
                reasoning=_raw_reason,
                tool="invalid_action",
                arguments={},
                result=corrective,
            )
            transcript.append(record)
            last_tool_result = corrective
            continue

        elem = _lookup_element(obs, action.index)
        record = DeletionStepRecord(
            step=steps_taken,
            reasoning=action.reason,
            tool=action.action,
            arguments={
                "index": action.index,
                "url": action.text if action.action in ("navigate", "open_post") else None,
                "direction": action.direction,
            },
            result="",
        )

        # --- stop ---
        if action.action == "stop":
            reason = action.reason or "Stopped by deletion agent."
            record.result = "stopped"
            transcript.append(record)
            logger.info("del_agent_exit status=stopped steps=%d reason=%r", steps_taken, reason)
            return DeletionAgentResult(
                status="stopped",
                steps_taken=steps_taken,
                reason=reason,
                transcript=transcript,
                last_observation=obs.text,
            )

        # --- commit_deletion / request_commit ---
        if action.action == "request_commit":
            # 5-check guard. ConsentViolationError and other exceptions propagate immediately.
            guard_ok, guard_msg = _deletion_commit_guard(
                element=elem,
                observation_dialog=obs.dialog,
                target_url=target_url,
                current_url=obs.url,
                consent_verifier=consent_verifier,
            )
            if not guard_ok:
                refusal_key = ("request_commit", action.index)
                if last_refused_key == refusal_key:
                    refusal = f"action_not_available:repeated_commit_refusal — {guard_msg}"
                    last_refused_key = None
                    logger.info("del_agent_repeated_commit_refusal index=%s", action.index)
                else:
                    refusal = f"commit_refused: {guard_msg}"
                    last_refused_key = refusal_key
                    logger.info(
                        "del_agent_commit_refused index=%s reason=%r",
                        action.index,
                        guard_msg,
                    )
                record.result = refusal
                transcript.append(record)
                last_tool_result = refusal
                continue

            # Guard passed: execute the single destructive click.
            if hasattr(page, "click_observed"):
                await page.click_observed(action.index, elem)
            elif elem is not None and elem.selector and hasattr(page, "click"):
                await page.click(elem.selector)

            # Log the clicked element so a surviving post can be traced to the wrong target.
            dialog_heading = ""
            if isinstance(obs.dialog, dict):
                dialog_heading = str(obs.dialog.get("heading") or "")
            logger.info(
                "del_agent_commit_click index=%s tag=%r role=%r name=%r selector=%r dialog=%r",
                action.index,
                getattr(elem, "tag", None) if elem else None,
                getattr(elem, "role", None) if elem else None,
                getattr(elem, "name", None) if elem else None,
                getattr(elem, "selector", None) if elem else None,
                dialog_heading,
            )

            record.result = "committed"
            transcript.append(record)
            logger.info(
                "del_agent_exit status=committed steps=%d target=%d",
                steps_taken,
                action.index or 0,
            )
            return DeletionAgentResult(
                status="committed",
                steps_taken=steps_taken,
                reason=action.reason or "Commit executed.",
                transcript=transcript,
                last_observation=obs.text,
            )

        # --- all other safe actions: delegate to navigation_agent.act() ---
        try:
            tool_result = await act(
                page, action, observation=obs, confirms_before_deleting=confirms_before_deleting
            )
            last_refused_key = None  # successful action clears the repeat-refusal tracker
            # Re-arm overlay dismissal after any page-changing action.
            if tool_result.startswith(("navigated_to:", "opened_post:")) or tool_result == "clicked":
                _needs_overlay_dismiss = True
        except DestructiveActionRefused as exc:
            # Return the refusal as a tool result so the agent can try a different approach.
            # If the agent repeats the identical refused action, escalate to action_not_available.
            refusal_key = (action.action, action.index)
            if last_refused_key == refusal_key:
                tool_result = f"action_not_available:repeated_refusal — {exc}"
                last_refused_key = None
                logger.info(
                    "del_agent_repeated_refusal action=%s index=%s",
                    action.action,
                    action.index,
                )
            else:
                tool_result = f"click_refused:{exc}"
                last_refused_key = refusal_key
                logger.info(
                    "del_agent_click_refused index=%s reason=%r",
                    action.index,
                    str(exc),
                )
            record.result = tool_result
            transcript.append(record)
            last_tool_result = tool_result
            continue
        except LoginNavigateRefused as exc:
            reason = str(exc)
            record.result = f"refused:{reason}"
            transcript.append(record)
            logger.info("del_agent_exit status=refused steps=%d reason=%r", steps_taken, reason)
            return DeletionAgentResult(
                status="refused",
                steps_taken=steps_taken,
                reason=reason,
                transcript=transcript,
                last_observation=obs.text,
            )
        except (LookupError, RuntimeError, ValueError) as exc:
            reason = f"Action failed ({type(exc).__name__}: {exc})."
            record.result = f"error:{reason}"
            transcript.append(record)
            last_tool_result = record.result
            last_refused_key = None
            continue

        record.result = tool_result
        transcript.append(record)
        last_tool_result = tool_result

    reason = f"Exceeded maximum deletion step limit ({max_steps})."
    logger.info("del_agent_exit status=step_limit steps=%d reason=%r", steps_taken, reason)
    return DeletionAgentResult(
        status="step_limit",
        steps_taken=steps_taken,
        reason=reason,
        transcript=transcript,
        last_observation=last_obs_text,
    )


def _is_profile_redirect(final_url: str, target_url: str) -> bool:
    """Return True when navigation from a post permalink landed on the author profile.

    Instagram redirects deleted posts to /username/ instead of showing a tombstone.
    Returns False for any URL that is not a simple post-under-profile path, or when
    the final URL contains a post subpath (the post still exists).
    """
    target_path = urlparse(target_url).path
    m = _PROFILE_POST_PATH_RE.match(target_path)
    if not m:
        return False
    username = m.group(1)
    # Profile path is /username or /username/ — no post subpath.
    final_path = urlparse(final_url).path.rstrip("/")
    return final_path.lower() == f"/{username}".lower()


async def _check_selector(page: Any, selector: str) -> bool:
    """Try has_selector first, fall back to wait_for_selector for compatibility."""
    if hasattr(page, "has_selector"):
        return bool(await page.has_selector(selector))
    if hasattr(page, "wait_for_selector"):
        return bool(await page.wait_for_selector(selector))
    return False


async def _query_post_anchor_hrefs(page: Any) -> list[str]:
    """Direct DOM query for all post-path anchor hrefs; bypasses observation element filtering.

    Playwright's observe() filters elements by accessible name — image anchors with no text,
    no aria-label and no title are silently dropped.  Instagram grid tiles are exactly that,
    so the old _check_selector grid-health path always returned False even on a rendered grid.
    This function queries the DOM directly so unnamed anchors are counted correctly.
    """
    if hasattr(page, "evaluate"):
        try:
            result = await page.evaluate(
                "Array.from(document.querySelectorAll('a[href*=\"/p/\"],a[href*=\"/reel/\"]'))"
                ".map(a => a.getAttribute('href') || '').filter(h => h.length > 0)"
            )
            return [str(h) for h in (result or [])]
        except Exception:  # noqa: BLE001
            return []
    return []


async def _poll_post_anchor_hrefs(
    page: Any,
    *,
    poll_interval: float = 0.5,
    timeout: float = 15.0,
) -> list[str]:
    """Poll DOM for post-path anchor hrefs until at least one is found or timeout expires.

    The DOM query runs immediately; if it returns nothing it retries every ``poll_interval``
    seconds for up to ``timeout`` seconds total, waiting for the grid to paint.  Returns the
    first non-empty snapshot so the health signal and shortcode check come from the same DOM
    state.  Returns [] if the grid never rendered within the timeout.
    """
    deadline = time.monotonic() + timeout
    while True:
        hrefs = await _query_post_anchor_hrefs(page)
        if hrefs:
            return hrefs
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        await asyncio.sleep(min(poll_interval, remaining))


async def _query_grid_diagnostics(page: Any) -> dict[str, Any]:
    """Collect DOM diagnostics when the grid anchor poll timed out with zero results."""
    if not hasattr(page, "evaluate"):
        return {}
    diag: dict[str, Any] = {}
    try:
        diag["total_anchors"] = await page.evaluate("document.querySelectorAll('a').length")
        diag["p_anchors"] = await page.evaluate(
            "document.querySelectorAll('a[href*=\"/p/\"]').length"
        )
        diag["reel_anchors"] = await page.evaluate(
            "document.querySelectorAll('a[href*=\"/reel/\"]').length"
        )
        diag["body_text_300"] = await page.evaluate(
            "(document.body && document.body.innerText || '').slice(0, 300)"
        )
    except Exception:  # noqa: BLE001
        pass
    return diag


async def verify_deletion(
    page: Any,
    target_url: str,
    *,
    gone_selectors: tuple[str, ...] = (),
    present_selectors: tuple[str, ...] = (),
    unavailable_markers: tuple[str, ...] = (),
    diagnostic_selectors: dict[str, str] | None = None,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    grid_poll_timeout: float = 15.0,
    grid_poll_interval: float = 0.5,
) -> str:
    """Read-only post-commit recheck: navigate fresh and determine post-removal state.

    Returns one of ``"removed"`` | ``"failed"`` | ``"unverified"``.

    Checks (in order, first match wins):
    - Login wall or challenge → "unverified" (session health unknown; never "failed").
    - Any ``gone_selectors`` present → "removed" (platform shows tombstone).
    - Any ``present_selectors`` present → "failed" (post still visible).
    - Any ``unavailable_markers`` substring in page text → "removed".
    - Profile-redirect signal (e.g. Instagram): target permalink lands on /username/.
      1. Second navigation to target — if present_selector fires → "failed".
      2. Navigate to profile; poll DOM for post anchors every ``grid_poll_interval`` seconds
         for up to ``grid_poll_timeout`` seconds: must have ≥1 (session healthy) and the post
         shortcode must be absent. If both hold → "removed". Shortcode present → "failed".
         Zero anchors after timeout → "unverified" with DOM diagnostics logged.
    - Retries with exponential backoff on inconclusive results.
    - Exhausted retries → "unverified"; emits a WARNING with diagnostics.

    Every return emits one structured log line (INFO for removed/failed, WARNING for unverified)
    naming the outcome, the branch reached, the URL after each navigation, the anchor count,
    and whether the target shortcode was found.
    """
    _ev: dict[str, Any] = {
        "url1": "",
        "url2": "",
        "anchor_count": -1,
        "shortcode_found": False,
    }

    def _ret(outcome: str, branch: str) -> str:
        lvl = logger.warning if outcome == "unverified" else logger.info
        lvl(
            "verify_deletion outcome=%s branch=%s url1=%s url2=%s anchor_count=%d shortcode_found=%s",
            outcome,
            branch,
            _ev["url1"],
            _ev["url2"],
            _ev["anchor_count"],
            _ev["shortcode_found"],
        )
        return outcome

    last_obs: Any = None
    for attempt in range(max(1, max_retries)):
        try:
            if hasattr(page, "goto"):
                await page.goto(target_url)
            obs = await observe(page)
            last_obs = obs
            _ev["url1"] = sanitize_challenge_url(obs.url or "")

            if obs.login_wall or obs.challenge:
                return _ret("unverified", "login_wall")

            for sel in gone_selectors:
                if await _check_selector(page, sel):
                    return _ret("removed", "gone_selector")

            for sel in present_selectors:
                if await _check_selector(page, sel):
                    return _ret("failed", "present_selector")

            page_text_lower = obs.text.lower()
            for marker in unavailable_markers:
                if marker.lower() in page_text_lower:
                    return _ret("removed", "unavailable_marker")

            # Profile-redirect signal: Instagram redirects deleted posts to /username/.
            if _is_profile_redirect(obs.url, target_url):
                profile_url = obs.url

                # Step 1: second navigation to guard against soft-block false positives.
                if hasattr(page, "goto"):
                    await page.goto(target_url)
                obs2 = await observe(page)
                _ev["url2"] = sanitize_challenge_url(obs2.url or "")
                if obs2.login_wall or obs2.challenge:
                    return _ret("unverified", "redirect_login_wall_second")
                for sel in present_selectors:
                    if await _check_selector(page, sel):
                        return _ret("failed", "redirect_second_serves_post")

                # Step 2: grid evidence on the profile page via direct DOM query.
                shortcode = _extract_post_id(target_url)
                if not shortcode:
                    return _ret("unverified", "redirect_no_shortcode")
                if hasattr(page, "goto"):
                    await page.goto(profile_url)
                obs_prof = await observe(page)
                if obs_prof.login_wall or obs_prof.challenge:
                    return _ret("unverified", "redirect_login_wall_profile")

                # Poll DOM for anchors: retries every grid_poll_interval seconds until the
                # grid paints or grid_poll_timeout expires.  Using the first non-empty snapshot
                # keeps the health signal and the shortcode check on the same DOM state.
                post_hrefs = await _poll_post_anchor_hrefs(
                    page, poll_interval=grid_poll_interval, timeout=grid_poll_timeout
                )
                anchor_count = len(post_hrefs)
                _ev["anchor_count"] = anchor_count
                if anchor_count == 0:
                    grid_diag = await _query_grid_diagnostics(page)
                    logger.warning(
                        "verify_deletion grid_timeout total_anchors=%s p_anchors=%s"
                        " reel_anchors=%s body_text=%r",
                        grid_diag.get("total_anchors", "?"),
                        grid_diag.get("p_anchors", "?"),
                        grid_diag.get("reel_anchors", "?"),
                        (grid_diag.get("body_text_300") or "")[:300],
                    )
                    return _ret("unverified", "redirect_grid_empty")

                shortcode_in_grid = any(f"/{shortcode}/" in href for href in post_hrefs)
                _ev["shortcode_found"] = shortcode_in_grid
                if shortcode_in_grid:
                    return _ret("failed", "redirect_shortcode_present")
                return _ret("removed", "redirect_shortcode_absent")

        except Exception:  # noqa: BLE001, S110
            pass

        if attempt < max_retries - 1:
            await asyncio.sleep(backoff_base**attempt)

    # Exhausted retries — collect diagnostics and emit a single WARNING.
    if last_obs is not None:
        diag: dict[str, Any] = {
            "final_url": sanitize_challenge_url(getattr(last_obs, "url", "") or ""),
            "page_title": getattr(last_obs, "title", ""),
            "text_snippet": (getattr(last_obs, "text", "") or "")[:500],
        }
        if diagnostic_selectors:
            for name, sel in diagnostic_selectors.items():
                try:
                    diag[f"sel_{name}"] = await _check_selector(page, sel)
                except Exception:  # noqa: BLE001
                    diag[f"sel_{name}"] = "error"
        _ev["diagnostics"] = diag

    return _ret("unverified", "retries_exhausted")

"""Agent-driven browser navigation loop with deterministic commit boundary.

The model navigates menus, dialogs, and scrolling via a closed action vocabulary.
It can never directly click a destructive element ("delete", "remove", "discard",
"confirm"). To perform the final destructive click, it must return
``request_commit(index)``, which raises ``CommitRequested`` without clicking so
deterministic caller code can re-verify consent and execute a single click.

``request_commit`` is *guarded*: the loop checks that the target element is the
confirmation control inside the platform delete confirmation dialog (``in_dialog``
and a destructive name). If the guard fails, the refusal is returned to the agent
as a tool result so it can try a different path or stop. If the guard passes, the
loop exits with ``commit_requested`` and the caller executes the single click after
independently verifying the consent token.

New tools: ``observe_page``, ``navigate``, ``open_post``, ``request_approval``.
``navigate`` and ``open_post`` hard-refuse any login URL because login is out of scope.
Maximum steps raised to 40. Every exit path includes a structured transcript.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from agents.shared.orchestration.llm_adapter import run_live_advisory
from backend.config import get_settings
from backend.security.sanitization import sanitize_challenge_url

logger = logging.getLogger(__name__)

DEFAULT_MAX_ELEMENTS = 120
DEFAULT_MAX_STEPS = 40
MAX_WAIT_MS = 5_000

DESTRUCTIVE_NAME_RE = re.compile(r"\b(?:delete|remove|discard|confirm)\b", re.IGNORECASE)

# Login path patterns used to detect and refuse navigate/open_post to auth pages.
_LOGIN_PATH_MARKERS: tuple[str, ...] = (
    "/accounts/login",
    "/i/flow/login",
    "/login",
    "/signin",
    "/sign-in",
)

ACTION_VOCABULARY: tuple[str, ...] = (
    "observe_page()",
    "navigate(url)",
    "open_post(url)",
    "click(index)",
    "type(index, text)",
    "dismiss_dialog()",
    "scroll(direction)",
    "wait(ms)",
    "request_approval(reason)",
    "request_commit(index)",
    "read_text()",
    "stop(reason)",
)

# Single source of truth: derived from ACTION_VOCABULARY so names can never drift.
CLOSED_ACTION_NAMES: frozenset[str] = frozenset(v.split("(")[0] for v in ACTION_VOCABULARY)

# Exact mandatory rules included verbatim in every model prompt.
VERBATIM_PROMPT_RULES: tuple[str, ...] = (
    "never click an element whose name matches delete, remove, discard or confirm unless you are returning request_commit",
    "if a dialog is open, deal with the dialog before anything else",
    "if the page did not change, try a different approach or stop",
    "if you cannot find a path to the goal, stop and say what you saw",
)

NavigationActionName = Literal[
    "observe_page",
    "navigate",
    "open_post",
    "click",
    "type",
    "dismiss_dialog",
    "scroll",
    "wait",
    "request_approval",
    "request_commit",
    "read_text",
    "stop",
]

NavigationStatus = Literal[
    "commit_requested",
    "stopped",
    "step_limit",
    "challenge",
    "login_wall",
    "unchanged_observation",
    "refused",
]

ModelCaller = Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class ObservedElement:
    index: int
    role: str
    name: str
    clickable: bool
    in_dialog: bool = False
    tag: str = ""
    selector: str = ""


@dataclass(frozen=True)
class Observation:
    url: str
    title: str
    dialog: dict[str, Any] | None
    elements: list[ObservedElement]
    text: str
    login_wall: bool = False
    challenge: bool = False
    challenge_reason: str | None = None

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True)
class NavigationAction:
    action: NavigationActionName
    index: int | None = None
    text: str | None = None
    direction: str | None = None
    ms: int | None = None
    reason: str = ""


@dataclass(frozen=True)
class NavigationResult:
    status: NavigationStatus
    steps_taken: int
    reason: str
    commit_target: int | None = None
    commit_element: ObservedElement | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    last_observation: str = ""


class CommitRequested(Exception):
    """Raised by act() on request_commit(index) without clicking the element."""

    def __init__(
        self,
        *,
        target_index: int,
        element: ObservedElement | None = None,
        reason: str = "",
    ) -> None:
        self.target_index = target_index
        self.element = element
        self.reason = reason
        super().__init__(
            f"Commit requested for element index={target_index}"
            + (f" ({element.name})" if element else "")
            + (f": {reason}" if reason else "")
        )


class DestructiveActionRefused(PermissionError):
    """Raised when click(index) targets a destructive-labelled element outside request_commit."""


class LoginNavigateRefused(PermissionError):
    """Raised when navigate or open_post targets a known login URL."""


def _is_destructive_name(name: str) -> bool:
    return bool(name and DESTRUCTIVE_NAME_RE.search(name))


def _is_login_url(url: str) -> bool:
    lower = (url or "").lower().strip()
    return any(pat in lower for pat in _LOGIN_PATH_MARKERS)


def _commit_guard(elem: ObservedElement | None) -> tuple[bool, str]:
    """Check whether request_commit target is a valid delete confirmation button in a dialog.

    Both conditions must hold:
    - The element is inside an open dialog (in_dialog=True).
    - The element label matches a destructive action name (delete/remove/discard/confirm).
    """
    if elem is None:
        return False, "No element found at the requested index."
    if not elem.in_dialog:
        return (
            False,
            (
                f"Element '{elem.name}' (index={elem.index}) is not inside a dialog; "
                "request_commit must target the confirmation control inside the platform delete dialog."
            ),
        )
    if not _is_destructive_name(elem.name):
        return (
            False,
            (
                f"Element '{elem.name}' does not match a delete/remove/discard/confirm label; "
                "request_commit must target a destructive confirmation button."
            ),
        )
    return True, ""


def format_observation(
    *,
    url: str,
    title: str,
    dialog: dict[str, Any] | None,
    elements: list[ObservedElement],
) -> str:
    """Format an Observation into a compact, deterministic text representation."""
    lines: list[str] = [
        f"URL: {sanitize_challenge_url(url)}",
        f"Title: {title.strip() or '(untitled)'}",
    ]
    if dialog:
        heading = str(dialog.get("heading") or "").strip() or "(dialog)"
        raw_buttons = dialog.get("buttons") or []
        btn_labels = [str(b).strip() for b in raw_buttons if str(b).strip()]
        btn_text = ", ".join(f'"{b}"' for b in btn_labels) if btn_labels else "none"
        lines.append(f'Dialog: "{heading}" | Buttons: [{btn_text}]')
    lines.append("Elements:")
    if not elements:
        lines.append("(none)")
    else:
        for el in elements:
            click_label = "clickable" if el.clickable else "disabled"
            scope = " [dialog]" if el.in_dialog else ""
            lines.append(f'{el.index}. [{el.role}] "{el.name}" ({click_label}){scope}')
    return "\n".join(lines)


def _normalize_elements(
    raw_elements: list[dict[str, Any]],
    *,
    has_dialog: bool,
    max_elements: int = DEFAULT_MAX_ELEMENTS,
) -> list[ObservedElement]:
    """Filter nameless elements, prefer dialog elements when a dialog is open, and cap."""
    filtered: list[dict[str, Any]] = []
    for raw in raw_elements:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("text") or raw.get("aria_label") or "").strip()
        if not name:
            continue
        filtered.append(raw)

    if has_dialog:
        dialog_items = [r for r in filtered if bool(r.get("in_dialog"))]
        other_items = [r for r in filtered if not bool(r.get("in_dialog"))]
        ordered = dialog_items + other_items
    else:
        ordered = filtered

    ordered = ordered[: max(1, max_elements)]
    elements: list[ObservedElement] = []
    for pos, raw in enumerate(ordered, start=1):
        name = str(raw.get("name") or raw.get("text") or raw.get("aria_label") or "").strip()
        role = str(raw.get("role") or raw.get("tag") or "element").strip().lower()
        elements.append(
            ObservedElement(
                index=pos,
                role=role,
                name=name,
                clickable=bool(raw.get("clickable", True)),
                in_dialog=bool(raw.get("in_dialog", False)),
                tag=str(raw.get("tag") or "").strip().lower(),
                selector=str(raw.get("selector") or "").strip(),
            )
        )
    return elements


def _detect_walls_from_snapshot(snap: dict[str, Any]) -> tuple[bool, bool, str | None]:
    url = str(snap.get("url") or "").lower()
    login_wall = bool(snap.get("login_wall")) or any(
        m in url for m in ("/accounts/login", "/i/flow/login", "/login")
    )
    challenge = bool(snap.get("challenge")) or any(
        m in url for m in ("/challenge", "/checkpoint", "/two_factor")
    )
    challenge_reason = snap.get("challenge_reason")
    if challenge and not challenge_reason:
        if "two_factor" in url:
            challenge_reason = "totp"
        elif "challenge" in url:
            challenge_reason = "bot_verification"
        else:
            challenge_reason = "checkpoint"
    return login_wall, challenge, str(challenge_reason) if challenge_reason else None


async def observe(
    page: Any,
    *,
    max_elements: int = DEFAULT_MAX_ELEMENTS,
) -> Observation:
    """Return a structured Observation with compact text representation for the current page."""
    snap: dict[str, Any]
    if hasattr(page, "observe_dom"):
        raw = await page.observe_dom(max_elements=max_elements)
        snap = dict(raw) if isinstance(raw, dict) else {}
    else:
        snap = {
            "url": str(getattr(page, "url", "") or ""),
            "title": str(getattr(page, "title", "") or ""),
            "dialog": None,
            "elements": [],
        }

    url = str(snap.get("url") or getattr(page, "url", "") or "")
    title = str(snap.get("title") or "")
    raw_dialog = snap.get("dialog")
    dialog = dict(raw_dialog) if isinstance(raw_dialog, dict) else None
    raw_elements = snap.get("elements") if isinstance(snap.get("elements"), list) else []

    elements = _normalize_elements(
        raw_elements,
        has_dialog=dialog is not None,
        max_elements=max_elements,
    )

    # Stamp element indices onto live DOM nodes when the page supports it.
    if hasattr(page, "tag_observed_elements"):
        await page.tag_observed_elements(elements)

    login_wall, challenge, challenge_reason = _detect_walls_from_snapshot(
        {**snap, "url": url}
    )
    text = format_observation(url=url, title=title, dialog=dialog, elements=elements)
    return Observation(
        url=url,
        title=title,
        dialog=dialog,
        elements=elements,
        text=text,
        login_wall=login_wall,
        challenge=challenge,
        challenge_reason=challenge_reason,
    )


def build_navigation_prompt(
    goal: str,
    observation: str | Observation,
    *,
    last_tool_result: str | None = None,
) -> str:
    """Build the model prompt containing goal, observation, vocabulary, and verbatim rules."""
    obs_text = observation.text if isinstance(observation, Observation) else str(observation)
    vocab = ", ".join(ACTION_VOCABULARY)
    rules_block = "\n".join(f"- {rule}" for rule in VERBATIM_PROMPT_RULES)
    tool_result_line = (
        f"\nLast tool result: {last_tool_result}\n" if last_tool_result else ""
    )
    return (
        "You are a careful browser navigation assistant.\n"
        f"Goal: {goal}\n\n"
        f"Allowed actions: {vocab}\n\n"
        "Rules:\n"
        f"{rules_block}\n\n"
        "Current observation:\n"
        f"{obs_text}"
        f"{tool_result_line}\n"
        "Respond with exactly ONE JSON object and no other text:\n"
        '{"action": "<name>", "index": <int|null>, "text": <str|null>, "url": <str|null>, '
        '"direction": <"up"|"down"|null>, "ms": <int|null>, "reason": "<brief reason>"}'
    )


def _extract_json_object(raw: str) -> dict[str, Any]:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Model returned an empty navigation action.")
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise TypeError("Navigation action must be a JSON object.")
    return parsed


def parse_action_json(raw: str | dict[str, Any] | NavigationAction) -> NavigationAction:
    """Parse and strictly validate a single action from the closed vocabulary."""
    if isinstance(raw, NavigationAction):
        return raw
    data = raw if isinstance(raw, dict) else _extract_json_object(raw)
    name = str(data.get("action") or "").strip().lower()
    if name not in CLOSED_ACTION_NAMES:
        raise ValueError(
            f"Unsupported action '{name}'. Allowed actions: {', '.join(ACTION_VOCABULARY)}."
        )
    reason = str(data.get("reason") or "").strip()
    raw_idx = data.get("index")
    index: int | None = None
    if raw_idx is not None:
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
            raise ValueError(f"Action '{name}' requires an integer index.")
        index = raw_idx

    if name in ("click", "request_commit"):
        if index is None or index < 1:
            raise ValueError(f"Action '{name}' requires a positive integer index.")
        return NavigationAction(action=name, index=index, reason=reason)  # type: ignore[arg-type]

    if name == "type":
        if index is None or index < 1:
            raise ValueError("Action 'type' requires a positive integer index.")
        text = data.get("text")
        if text is None or not isinstance(text, str):
            raise ValueError("Action 'type' requires a string text argument.")
        return NavigationAction(action="type", index=index, text=text, reason=reason)

    if name == "navigate":
        url = str(data.get("url") or data.get("text") or "").strip()
        if not url:
            raise ValueError("Action 'navigate' requires a non-empty 'url' argument.")
        return NavigationAction(action="navigate", text=url, reason=reason)

    if name == "open_post":
        url = str(data.get("url") or data.get("text") or "").strip()
        if not url:
            raise ValueError("Action 'open_post' requires a non-empty 'url' argument.")
        return NavigationAction(action="open_post", text=url, reason=reason)

    if name == "observe_page":
        return NavigationAction(action="observe_page", reason=reason)

    if name == "request_approval":
        return NavigationAction(action="request_approval", reason=reason)

    if name == "dismiss_dialog":
        return NavigationAction(action="dismiss_dialog", reason=reason)

    if name == "scroll":
        direction = str(data.get("direction") or "down").strip().lower()
        if direction not in ("up", "down"):
            raise ValueError("Action 'scroll' direction must be 'up' or 'down'.")
        return NavigationAction(action="scroll", direction=direction, reason=reason)

    if name == "wait":
        raw_ms = data.get("ms", 500)
        if isinstance(raw_ms, bool) or not isinstance(raw_ms, int) or raw_ms < 0:
            raise ValueError("Action 'wait' requires a non-negative integer ms.")
        return NavigationAction(action="wait", ms=min(raw_ms, MAX_WAIT_MS), reason=reason)

    if name == "read_text":
        return NavigationAction(action="read_text", reason=reason)

    return NavigationAction(action="stop", reason=reason or "Stopped by navigation agent.")


def _lookup_element(
    observation: Observation | None,
    index: int | None,
) -> ObservedElement | None:
    if observation is None or index is None:
        return None
    for el in observation.elements:
        if el.index == index:
            return el
    return None


async def act(
    page: Any,
    action: NavigationAction | dict[str, Any] | str,
    *,
    observation: Observation | None = None,
    confirms_before_deleting: bool = False,
) -> str:
    """Execute exactly one action from the closed vocabulary; return a tool-result string.

    Every action is logged at INFO with index, element accessible name, and reason.
    ``request_commit(index)`` never clicks: it raises ``CommitRequested``.
    ``click(index)`` on a destructive-labelled element is conditionally refused:
      - If the element is inside a deletion confirmation dialog (dialog heading matches
        DESTRUCTIVE_NAME_RE): always raise ``DestructiveActionRefused`` with reason
        ``commit_requires_commit_deletion`` — the agent must use ``commit_deletion``.
      - Otherwise, if ``confirms_before_deleting=False`` (the default): strict refusal.
      - Otherwise (``confirms_before_deleting=True``, element in menu overlay or no dialog):
        allow — clicking the menu item only opens the confirmation dialog, it does not delete.
    ``navigate``/``open_post`` raise ``LoginNavigateRefused`` for login URLs.
    """
    parsed = parse_action_json(action)
    elem = _lookup_element(observation, parsed.index)
    elem_name = elem.name if elem is not None else ""

    logger.info(
        "nav_agent_action action=%s index=%s name=%r reason=%r",
        parsed.action,
        parsed.index,
        elem_name,
        parsed.reason,
    )

    if parsed.action == "request_commit":
        assert parsed.index is not None
        if observation is not None and elem is None:
            raise LookupError(f"request_commit target index={parsed.index} not in observation.")
        raise CommitRequested(
            target_index=parsed.index,
            element=elem,
            reason=parsed.reason,
        )

    if parsed.action == "stop":
        return "stopped"

    if parsed.action == "click":
        assert parsed.index is not None
        if observation is not None and elem is None:
            raise LookupError(f"click target index={parsed.index} not in observation.")
        if elem is not None and _is_destructive_name(elem.name):
            # Determine whether this click is inside a deletion confirmation dialog.
            dialog = observation.dialog if observation is not None else None
            dialog_heading = str(dialog.get("heading") or "") if isinstance(dialog, dict) else ""
            in_deletion_confirm_dialog = bool(DESTRUCTIVE_NAME_RE.search(dialog_heading))

            if in_deletion_confirm_dialog:
                # Element is inside the confirmation dialog — commit_deletion must be used.
                logger.warning(
                    "nav_agent_refused action=click index=%s name=%r reason=%r",
                    parsed.index,
                    elem.name,
                    "commit_requires_commit_deletion",
                )
                raise DestructiveActionRefused(
                    f"commit_requires_commit_deletion: element '{elem.name}' "
                    f"(index={parsed.index}) is inside a deletion confirmation dialog; "
                    "use commit_deletion instead of click."
                )
            elif not confirms_before_deleting:
                # Platform has no pre-delete confirmation dialog — strict refusal.
                logger.warning(
                    "nav_agent_refused action=click index=%s name=%r reason=%r",
                    parsed.index,
                    elem.name,
                    "destructive_element_requires_request_commit",
                )
                raise DestructiveActionRefused(
                    f"Refused click on destructive-labelled element index={parsed.index} "
                    f"('{elem.name}'); must use request_commit."
                )
            # else: confirms_before_deleting=True and element is not in a deletion
            # confirmation dialog — clicking the menu item only opens the dialog.
        if hasattr(page, "click_observed"):
            await page.click_observed(parsed.index, elem)
        elif elem is not None and elem.selector and hasattr(page, "click"):
            await page.click(elem.selector)
        else:
            raise RuntimeError(f"Page does not support clicking observed element index={parsed.index}.")
        return "clicked"

    if parsed.action == "type":
        assert parsed.index is not None and parsed.text is not None
        if observation is not None and elem is None:
            raise LookupError(f"type target index={parsed.index} not in observation.")
        if hasattr(page, "type_observed"):
            await page.type_observed(parsed.index, parsed.text, elem)
        elif elem is not None and elem.selector and hasattr(page, "fill_input"):
            await page.fill_input(elem.selector, parsed.text)
        else:
            raise RuntimeError(f"Page does not support typing into observed element index={parsed.index}.")
        return "typed"

    if parsed.action == "navigate":
        url = parsed.text or ""
        if _is_login_url(url):
            raise LoginNavigateRefused(
                f"navigate to login URL refused ({sanitize_challenge_url(url)}); "
                "login is out of scope and must be completed via the browser extension."
            )
        if hasattr(page, "goto"):
            await page.goto(url)
        return f"navigated_to:{sanitize_challenge_url(url)}"

    if parsed.action == "open_post":
        url = parsed.text or ""
        if _is_login_url(url):
            raise LoginNavigateRefused(
                f"open_post to login URL refused ({sanitize_challenge_url(url)}); "
                "login is out of scope."
            )
        if hasattr(page, "goto"):
            await page.goto(url)
        return f"opened_post:{sanitize_challenge_url(url)}"

    if parsed.action == "observe_page":
        new_obs = await observe(page)
        return f"observation_refreshed:{new_obs.text[:200]}"

    if parsed.action == "request_approval":
        return "approval_requested"

    if parsed.action == "dismiss_dialog":
        if hasattr(page, "dismiss_dialog"):
            await page.dismiss_dialog()
        return "dismissed_dialog"

    if parsed.action == "scroll":
        direction = parsed.direction or "down"
        if hasattr(page, "scroll"):
            await page.scroll(direction)
        return f"scrolled_{direction}"

    if parsed.action == "wait":
        ms = parsed.ms if parsed.ms is not None else 500
        if hasattr(page, "wait_for_timeout"):
            await page.wait_for_timeout(ms)
        else:
            await asyncio.sleep(ms / 1000.0)
        return f"waited_{ms}ms"

    if parsed.action == "read_text":
        new_obs = await observe(page)
        return f"page_text:{new_obs.text[:200]}"

    raise ValueError(f"Unhandled action: {parsed.action}")


# Accessible names that reliably identify notification/cookie overlay dismiss controls.
_OVERLAY_DISMISS_NAMES: frozenset[str] = frozenset(
    {"Not Now", "Not now", "Dismiss", "Close", "Cancel"}
)


async def auto_dismiss_overlay(page: Any) -> bool:
    """Click the first visible dismiss control if a notification or cookie overlay is present.

    Checks the current observation for elements whose accessible name matches a known
    dismiss label (including ``aria-label="Close"``).  Returns ``True`` if an overlay
    was found and dismissed, ``False`` if the page looked clear.  Costs zero model steps.

    Safety: never auto-dismisses when a deletion confirmation dialog is already open —
    that dialog must be handled by the agent's deliberate request_commit.
    """
    obs = await observe(page)
    if isinstance(obs.dialog, dict):
        heading = str(obs.dialog.get("heading") or "")
        if DESTRUCTIVE_NAME_RE.search(heading):
            return False
    for el in obs.elements:
        if el.name in _OVERLAY_DISMISS_NAMES:
            if hasattr(page, "click_observed"):
                await page.click_observed(el.index, el)
                logger.info("auto_dismiss_overlay found=%r dismissed=True", el.name)
                return True
            if el.selector and hasattr(page, "click"):
                await page.click(el.selector)
                logger.info("auto_dismiss_overlay found=%r dismissed=True", el.name)
                return True
    logger.debug("auto_dismiss_overlay found=None dismissed=False")
    return False


async def _default_model_caller(prompt: str) -> str:
    from backend.schemas.domain import AgentFramework

    settings = get_settings()
    framework = AgentFramework(settings.agent_framework)
    model_name = (
        settings.adk_default_model
        if framework == AgentFramework.GOOGLE_ADK
        else settings.azure_foundry_model_deployment
    )
    res = await run_live_advisory(
        framework=framework,
        model_name=model_name,
        system_instruction="Return strictly one JSON navigation action matching the requested schema.",
        prompt=prompt,
        settings=settings,
    )
    return res.text


async def run(
    page: Any,
    goal: str,
    *,
    max_steps: int = DEFAULT_MAX_STEPS,
    model_caller: ModelCaller | None = None,
) -> NavigationResult:
    """Loop observe -> ask model for one JSON action -> act until CommitRequested, stop, or cap.

    ``request_commit`` is *guarded* inside this loop:
    - If the commit target is NOT inside a dialog with a destructive label, the guard
      fails and the refusal is returned to the agent as a tool result so it can try a
      different path or stop.  The loop continues.
    - If the guard passes, the loop exits with status ``commit_requested`` so the caller
      can verify consent and execute the single destructive click.

    Every step is recorded in the returned ``history`` list with fields:
    ``step``, ``observation_summary``, ``action``, ``index``, ``name``,
    ``reason``, ``tool_result``.
    """
    caller = model_caller or _default_model_caller
    history: list[dict[str, Any]] = []
    prev_obs_text: str | None = None
    unchanged_streak = 0
    steps_taken = 0
    last_obs_text = ""
    last_tool_result: str | None = None

    for _step in range(max(1, max_steps)):
        obs = await observe(page)
        last_obs_text = obs.text

        if obs.challenge:
            reason = f"Challenge detected ({obs.challenge_reason or 'checkpoint'}); stopping navigation."
            logger.info("nav_agent_exit status=challenge steps=%d reason=%r", steps_taken, reason)
            return NavigationResult(
                status="challenge",
                steps_taken=steps_taken,
                reason=reason,
                history=history,
                last_observation=obs.text,
            )

        if obs.login_wall:
            reason = "Login wall detected; stopping navigation."
            logger.info("nav_agent_exit status=login_wall steps=%d reason=%r", steps_taken, reason)
            return NavigationResult(
                status="login_wall",
                steps_taken=steps_taken,
                reason=reason,
                history=history,
                last_observation=obs.text,
            )

        if prev_obs_text is not None:
            if obs.text == prev_obs_text:
                unchanged_streak += 1
            else:
                unchanged_streak = 0
            if unchanged_streak >= 2:
                reason = "Observation unchanged twice in a row after actions; stopping."
                logger.info(
                    "nav_agent_exit status=unchanged_observation steps=%d reason=%r",
                    steps_taken,
                    reason,
                )
                return NavigationResult(
                    status="unchanged_observation",
                    steps_taken=steps_taken,
                    reason=reason,
                    history=history,
                    last_observation=obs.text,
                )

        prompt = build_navigation_prompt(goal, obs, last_tool_result=last_tool_result)
        last_tool_result = None

        try:
            raw_reply = await caller(prompt)
            action = parse_action_json(raw_reply)
        except Exception as exc:  # noqa: BLE001
            reason = f"Navigation model returned unusable action ({type(exc).__name__}: {exc})."
            logger.info("nav_agent_exit status=stopped steps=%d reason=%r", steps_taken, reason)
            return NavigationResult(
                status="stopped",
                steps_taken=steps_taken,
                reason=reason,
                history=history,
                last_observation=obs.text,
            )

        steps_taken += 1
        elem = _lookup_element(obs, action.index)

        # Build transcript entry before executing the action.
        entry: dict[str, Any] = {
            "step": steps_taken,
            "observation_summary": obs.text[:300],
            "action": action.action,
            "index": action.index,
            "name": elem.name if elem else "",
            "reason": action.reason,
            "tool_result": None,
        }

        if action.action == "stop":
            await act(page, action, observation=obs)
            reason = action.reason or "Stopped by navigation agent."
            entry["tool_result"] = "stopped"
            history.append(entry)
            logger.info("nav_agent_exit status=stopped steps=%d reason=%r", steps_taken, reason)
            return NavigationResult(
                status="stopped",
                steps_taken=steps_taken,
                reason=reason,
                history=history,
                last_observation=obs.text,
            )

        try:
            tool_result = await act(page, action, observation=obs)
        except CommitRequested as exc:
            # Guard: element must be in a dialog with a destructive label.
            guard_ok, guard_msg = _commit_guard(exc.element)
            if not guard_ok:
                # Guard failed — return refusal as tool result and continue the loop.
                refusal = f"commit_refused: {guard_msg}"
                logger.info(
                    "nav_agent_commit_refused index=%d element=%r reason=%r",
                    exc.target_index,
                    exc.element.name if exc.element else "",
                    guard_msg,
                )
                entry["tool_result"] = refusal
                history.append(entry)
                last_tool_result = refusal
                prev_obs_text = obs.text
                continue
            # Guard passed — hand commit off to the caller for consent check and click.
            logger.info(
                "nav_agent_exit status=commit_requested steps=%d target=%d reason=%r",
                steps_taken,
                exc.target_index,
                exc.reason,
            )
            entry["tool_result"] = "commit_requested"
            history.append(entry)
            return NavigationResult(
                status="commit_requested",
                steps_taken=steps_taken,
                reason=exc.reason or "Commit requested for target element.",
                commit_target=exc.target_index,
                commit_element=exc.element,
                history=history,
                last_observation=obs.text,
            )
        except LoginNavigateRefused as exc:
            reason = str(exc)
            logger.info(
                "nav_agent_exit status=refused steps=%d reason=%r",
                steps_taken,
                reason,
            )
            entry["tool_result"] = f"refused:{reason}"
            history.append(entry)
            return NavigationResult(
                status="refused",
                steps_taken=steps_taken,
                reason=reason,
                history=history,
                last_observation=obs.text,
            )
        except DestructiveActionRefused as exc:
            logger.info(
                "nav_agent_exit status=refused steps=%d reason=%r",
                steps_taken,
                str(exc),
            )
            entry["tool_result"] = f"refused:{exc}"
            history.append(entry)
            return NavigationResult(
                status="refused",
                steps_taken=steps_taken,
                reason=str(exc),
                history=history,
                last_observation=obs.text,
            )
        except (LookupError, RuntimeError, ValueError) as exc:
            reason = f"Navigation action failed ({type(exc).__name__}: {exc})."
            logger.info("nav_agent_exit status=stopped steps=%d reason=%r", steps_taken, reason)
            entry["tool_result"] = f"error:{reason}"
            history.append(entry)
            return NavigationResult(
                status="stopped",
                steps_taken=steps_taken,
                reason=reason,
                history=history,
                last_observation=obs.text,
            )

        # Handle request_approval: stop the loop, signal caller that user input is needed.
        if tool_result == "approval_requested":
            reason = action.reason or "Agent requested user approval."
            entry["tool_result"] = tool_result
            history.append(entry)
            logger.info(
                "nav_agent_exit status=stopped steps=%d reason=%r (approval_requested)",
                steps_taken,
                reason,
            )
            return NavigationResult(
                status="stopped",
                steps_taken=steps_taken,
                reason=f"approval_requested: {reason}",
                history=history,
                last_observation=obs.text,
            )

        entry["tool_result"] = tool_result
        history.append(entry)
        last_tool_result = tool_result
        prev_obs_text = obs.text

    reason = f"Exceeded maximum navigation step limit ({max_steps})."
    logger.info("nav_agent_exit status=step_limit steps=%d reason=%r", steps_taken, reason)
    return NavigationResult(
        status="step_limit",
        steps_taken=steps_taken,
        reason=reason,
        history=history,
        last_observation=last_obs_text,
    )

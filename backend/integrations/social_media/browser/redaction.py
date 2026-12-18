"""Screenshot and trace redaction helpers for browser sessions."""

from typing import Any


async def capture_safe_screenshot(
    page: Any,
    *,
    is_auth_or_challenge_page: bool,
    mask_selectors: list[str] | None = None,
) -> bytes | None:
    """Capture a screenshot with masked sensitive inputs, dropping login/challenge captures if unverified.

    Rule 8: Never capture unmasked passwords or OTPs. Drop login page screenshots completely
    if masking cannot be guaranteed.
    """
    if is_auth_or_challenge_page:
        if not mask_selectors or not hasattr(page, "screenshot_masked"):
            return None
        try:
            return await page.screenshot_masked(mask_selectors)
        except (RuntimeError, ValueError, TypeError, OSError):
            return None

    if hasattr(page, "screenshot"):
        return await page.screenshot()
    return None

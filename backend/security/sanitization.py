"""Sanitization, prompt-injection defense, and strict secret/OTP log redaction."""

import re
from urllib.parse import urlparse, urlunparse

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\b(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}\b")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|otp|totp|code|token|secret)\s*[:=]\s*['\"]?([^\s,'\";]+)['\"]?"
)


def wrap_untrusted_text(raw_text: str, source: str, max_chars: int = 2000) -> str:
    """Strip control characters and wrap untrusted text in explicit data delimiters."""
    cleaned = _CONTROL_CHARS_RE.sub("", raw_text or "")
    cleaned = cleaned.replace("</untrusted_content>", "[/untrusted_content]")
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "...[truncated]"
    return f'<untrusted_content source="{source}">\n{cleaned}\n</untrusted_content>'


def create_redacted_preview(raw_text: str, max_chars: int = 160) -> str:
    """Produce a PII-minimized preview string for database display."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw_text or "").strip()
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 3] + "..."
    return cleaned


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    """Scrub passwords, OTPs, and sensitive key-value patterns from logs, errors, and traces."""
    out = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text or "")
    for secret in extra_secrets or []:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    return out


def sanitize_challenge_url(raw_url: str) -> str:
    """Strip query strings and fragments from challenge URLs so tokens/codes are never stored."""
    parsed = urlparse(raw_url or "")
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))

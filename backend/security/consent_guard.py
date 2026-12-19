"""Deterministic consent and authorization enforcement independent of AI agents."""

from datetime import UTC, datetime
from uuid import UUID

from backend.schemas.domain import (
    ConsentActionType,
    ConsentRead,
    FootprintRead,
    MatchClassification,
)


class ConsentViolationError(PermissionError):
    """Raised when a destructive or restricted action lacks valid deterministic authorization."""


def build_account_deletion_phrase(platform_slug: str, username_or_id: str) -> str:
    """Expected explicit confirmation phrase for irreversible account deletion."""
    return f"DELETE {platform_slug.upper()} {username_or_id}".strip()


def validate_consent_active(consent: ConsentRead, now: datetime | None = None) -> None:
    """Verify consent has not been revoked or expired."""
    current = now or datetime.now(UTC)
    if consent.revoked_at is not None:
        raise ConsentViolationError("Consent has been revoked by the user.")
    if consent.expires_at is not None and consent.expires_at <= current:
        raise ConsentViolationError("Consent has expired.")


def validate_content_removal_authorization(
    *,
    user_id: UUID,
    campaign_id: UUID,
    footprint: FootprintRead,
    consent: ConsentRead,
    identity_signals: list[str] | None = None,
    now: datetime | None = None,
) -> None:
    """Enforce deterministic rules before executing any content removal."""
    if footprint.user_id != user_id or consent.user_id != user_id:
        raise ConsentViolationError("Cross-tenant access denied.")
    if footprint.campaign_id != campaign_id or consent.campaign_id != campaign_id:
        raise ConsentViolationError("Consent does not match the active campaign.")
    if consent.action_type != ConsentActionType.CONTENT_REMOVAL:
        raise ConsentViolationError("Consent action_type must be content_removal.")

    validate_consent_active(consent, now=now)

    allowed_ids = {str(fid) for fid in consent.target_scope.get("footprint_ids", [])}
    if str(footprint.id) not in allowed_ids:
        raise ConsentViolationError("Target footprint is not included in the approved consent scope.")

    if footprint.match_classification == MatchClassification.FALSE_POSITIVE:
        raise ConsentViolationError("Cannot delete content classified as false_positive.")
    if footprint.match_classification != MatchClassification.CONFIRMED_MATCH:
        raise ConsentViolationError(
            "Content removal requires confirmed_match from an exact handle match."
        )
    if "authenticated_handle_match" not in set(identity_signals or []):
        raise ConsentViolationError(
            "Content removal refused: footprint lacks authenticated_handle_match ownership proof."
        )


def validate_account_deletion_authorization(
    *,
    user_id: UUID,
    campaign_id: UUID,
    vault_id: UUID,
    consent: ConsentRead,
    now: datetime | None = None,
) -> None:
    """Enforce explicit per-account confirmation before irreversible account deletion."""
    if consent.user_id != user_id or consent.campaign_id != campaign_id:
        raise ConsentViolationError("Account deletion consent ownership mismatch.")
    if consent.action_type != ConsentActionType.ACCOUNT_DELETION:
        raise ConsentViolationError("Consent action_type must be account_deletion.")
    if consent.vault_id != vault_id:
        raise ConsentViolationError("Account deletion consent is bound to a different vault account.")
    if not consent.confirmation_phrase_verified:
        raise ConsentViolationError(
            "Irreversible account deletion requires explicit confirmation phrase verification."
        )
    validate_consent_active(consent, now=now)

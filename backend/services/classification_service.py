"""Deterministic PII classification, identity matching, and duplicate detection."""

import re
from urllib.parse import parse_qs, urlparse
from uuid import UUID

from backend.integrations.social_media.base import DiscoveredItem
from backend.schemas.domain import (
    ContentType,
    FootprintRead,
    IdentityProfileRead,
    MatchClassification,
    PIICategory,
    PlatformSlug,
    VaultAccountStatusRead,
)
from backend.security.encryption import hash_identifier, sha256_text

_RESERVED_PATHS_BY_PLATFORM: dict[str, frozenset[str]] = {
    "twitter": frozenset(
        {"home", "explore", "i", "search", "notifications", "messages", "settings", "compose", "login"}
    ),
    "instagram": frozenset(
        {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "login"}
    ),
    "facebook": frozenset(
        {"watch", "groups", "events", "marketplace", "pages", "login", "checkpoint", "sharer"}
    ),
    "reddit": frozenset({"r", "comments", "login", "register", "settings", "message"}),
}
_DEFAULT_RESERVED_PATHS = frozenset(
    set().union(*_RESERVED_PATHS_BY_PLATFORM.values())
)


def canonicalize_handle(
    value: str | None, platform: PlatformSlug | str | None = None
) -> str | None:
    """Canonicalize a bare handle or profile URL per platform for exact ownership matching."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None

    plat_key = platform.value if isinstance(platform, PlatformSlug) else (str(platform).lower() if platform else "")
    reserved = _RESERVED_PATHS_BY_PLATFORM.get(plat_key, _DEFAULT_RESERVED_PATHS)

    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        path = parsed.path.strip("/")
        if not path:
            return None
        parts = [p for p in path.split("/") if p]
        if plat_key == "facebook" and parts[0].lower() == "profile.php":
            fb_id = parse_qs(parsed.query).get("id", [""])[0].strip()
            return f"id={fb_id.lower()}" if fb_id else None
        if parts[0].lower() in ("user", "u") and len(parts) > 1:
            candidate = parts[1]
        elif parts[0].lower() in reserved:
            return None
        else:
            candidate = parts[0]
    else:
        candidate = raw.strip("/")
        lower = candidate.lower()
        if lower.startswith("user/"):
            candidate = candidate[5:]
        elif lower.startswith("u/"):
            candidate = candidate[2:]
        candidate = candidate.lstrip("@").strip("/")
        if "/" in candidate or not candidate or candidate.lower() in reserved:
            return None

    normalized = candidate.lstrip("@").strip("/").lower()
    return normalized or None

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\b(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}\b")
_ADDRESS_HINT_RE = re.compile(r"\b(?:street|st\.|ave|avenue|blvd|road|rd\.|zip|located in|based in)\b", re.IGNORECASE)
_PROF_HINT_RE = re.compile(r"\b(?:engineer|developer|manager|ceo|founder|working at|works at|linkedin)\b", re.IGNORECASE)


def classify_personal_information(item: DiscoveredItem) -> list[PIICategory]:
    """Identify PII and sensitivity categories present in a discovered item."""
    categories: list[PIICategory] = []
    text = item.text_content or ""

    if item.content_type in (ContentType.POST, ContentType.COMMENT):
        categories.append(PIICategory.PUBLIC_CONTENT)
    elif item.content_type == ContentType.MEDIA:
        categories.append(PIICategory.MEDIA)
    elif item.content_type in (ContentType.PROFILE, ContentType.BIO_FIELD):
        categories.append(PIICategory.SOCIAL_ACTIVITY)

    if _EMAIL_RE.search(text) or _PHONE_RE.search(text):
        categories.append(PIICategory.CONTACT)
    if _ADDRESS_HINT_RE.search(text):
        categories.append(PIICategory.LOCATION)
    if _PROF_HINT_RE.search(text):
        categories.append(PIICategory.PROFESSIONAL)
    if item.metadata.get("has_media"):
        categories.append(PIICategory.MEDIA)
    if any(k in text.lower() for k in ("ssn", "passport", "dob", "born in", "birthday")):
        categories.append(PIICategory.PERSONAL_ID)

    # Deduplicate preserving order
    return list(dict.fromkeys(categories))


def assess_sensitivity_risk(categories: list[PIICategory]) -> str:
    """Classify overall privacy exposure severity based on detected PII categories."""
    cat_set = set(categories)
    if PIICategory.PERSONAL_ID in cat_set or (
        PIICategory.CONTACT in cat_set and PIICategory.LOCATION in cat_set
    ):
        return "high"
    if cat_set & {PIICategory.CONTACT, PIICategory.LOCATION, PIICategory.MEDIA, PIICategory.PROFESSIONAL}:
        return "medium"
    return "low"


def match_user_identity(
    *,
    item: DiscoveredItem,
    identity_profiles: list[IdentityProfileRead],
    vault_accounts: list[VaultAccountStatusRead],
    platform_id: UUID,
    platform: PlatformSlug | str | None = None,
) -> tuple[MatchClassification, float, list[str]]:
    """Compute conservative identity confidence score and match label.

    Safety rules:
    - Feed ownership requires an exact canonical handle match against the authenticated session handle.
    - A mismatched handle is positive evidence against ownership (0.15, author_handle_mismatch).
    - A missing author or session handle is unknown risk (0.40, author_handle_missing / authenticated_handle_missing).
    - A username match alone MUST NEVER exceed 0.45 or yield confirmed_match.
    """
    signals: list[str] = []

    # 1. Exact canonical handle ownership check (never trust bare authenticated_session_owner boolean)
    has_active_vault = any(
        v.platform_id == platform_id and v.status == "active" for v in vault_accounts
    )
    from_feed = (
        item.metadata.get("from_authenticated_feed") is True
        or "authenticated_session_handle" in item.metadata
    )
    session_handle = canonicalize_handle(
        item.metadata.get("authenticated_session_handle"), platform
    )
    item_handle = canonicalize_handle(item.author_handle, platform)

    if session_handle and item_handle:
        if has_active_vault and item_handle == session_handle:
            signals.append("authenticated_handle_match")
            return MatchClassification.CONFIRMED_MATCH, 0.98, signals
        if item_handle != session_handle:
            signals.append("author_handle_mismatch")
            return MatchClassification.REQUIRES_USER_REVIEW, 0.15, signals

    if has_active_vault and from_feed:
        if not session_handle:
            signals.append("authenticated_handle_missing")
            return MatchClassification.REQUIRES_USER_REVIEW, 0.40, signals
        if not item_handle:
            signals.append("author_handle_missing")
            return MatchClassification.REQUIRES_USER_REVIEW, 0.40, signals

    handle = item_handle or (item.author_handle or "").lstrip("@").lower()
    url = (item.source_url or "").lower()
    text_lower = (item.text_content or "").lower()
    author_name = str(item.metadata.get("author_name", "")).lower()
    item_location = str(item.metadata.get("location", "")).lower()

    username_matched = False
    url_matched = False
    name_matched = False
    location_matched = False
    keyword_matched = False
    email_hash_matched = False
    conflicting_name = False

    found_emails = _EMAIL_RE.findall(item.text_content or "")
    found_email_hashes = {hash_identifier(e) for e in found_emails}

    for profile in identity_profiles:
        known_handles = {u.lstrip("@").lower() for u in profile.known_usernames}
        if handle and handle in known_handles:
            username_matched = True

        known_urls = {u.rstrip("/").lower() for u in profile.known_profile_urls}
        if url and any(url.startswith(ku) for ku in known_urls):
            url_matched = True

        if profile.email_hashes and (found_email_hashes & set(profile.email_hashes)):
            email_hash_matched = True

        if profile.full_name:
            fn = profile.full_name.strip().lower()
            if fn and (fn in author_name or fn in text_lower):
                name_matched = True
            elif fn and author_name and fn not in author_name:
                conflicting_name = True

        if profile.location_hints and any(
            loc.lower() in item_location or loc.lower() in text_lower
            for loc in profile.location_hints
        ):
            location_matched = True

        if profile.bio_keywords and any(
            kw.lower() in text_lower for kw in profile.bio_keywords
        ):
            keyword_matched = True

    if username_matched:
        signals.append("username_match")
    if url_matched:
        signals.append("profile_url_match")
    if name_matched:
        signals.append("full_name_match")
    if location_matched:
        signals.append("location_hint_match")
    if keyword_matched:
        signals.append("bio_keyword_match")
    if email_hash_matched:
        signals.append("email_hash_match")
    if conflicting_name:
        signals.append("conflicting_display_name")

    if conflicting_name and not url_matched and not email_hash_matched:
        return MatchClassification.FALSE_POSITIVE, 0.15, signals

    if (url_matched or email_hash_matched) and (name_matched or username_matched):
        return MatchClassification.CONFIRMED_MATCH, 0.90, signals

    corroborating = sum(
        [url_matched, name_matched, location_matched, keyword_matched, email_hash_matched]
    )
    if username_matched and corroborating >= 2:
        return MatchClassification.CONFIRMED_MATCH, 0.85, signals
    if username_matched and corroborating == 1:
        return MatchClassification.POSSIBLE_MATCH, 0.65, signals
    if username_matched and corroborating == 0:
        # Strict guardrail: username alone <= 0.45 and never confirmed_match
        return MatchClassification.REQUIRES_USER_REVIEW, 0.45, signals

    if corroborating >= 2:
        return MatchClassification.POSSIBLE_MATCH, 0.60, signals

    return MatchClassification.FALSE_POSITIVE, 0.10, signals


def detect_duplicate_footprints(footprints: list[FootprintRead]) -> dict[UUID, UUID]:
    """Identify duplicate footprints by canonical URL or content hash.

    Returns mapping of {duplicate_footprint_id: primary_footprint_id}.
    """
    seen_urls: dict[str, UUID] = {}
    seen_hashes: dict[str, UUID] = {}
    duplicates: dict[UUID, UUID] = {}

    for fp in footprints:
        norm_url = fp.source_url.rstrip("/").lower()
        content_hash = fp.content_hash or (
            sha256_text(fp.redacted_preview) if fp.redacted_preview else None
        )

        if norm_url in seen_urls:
            duplicates[fp.id] = seen_urls[norm_url]
            continue
        if content_hash and content_hash in seen_hashes:
            duplicates[fp.id] = seen_hashes[content_hash]
            continue

        seen_urls[norm_url] = fp.id
        if content_hash:
            seen_hashes[content_hash] = fp.id

    return duplicates

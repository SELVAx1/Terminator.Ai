"""Shared domain enums and Pydantic schemas for Terminator (Browser-Session & Vault Mode)."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field


class AgentFramework(StrEnum):
    GOOGLE_ADK = "google_adk"
    AZURE_FOUNDRY = "azure_foundry"


class PlatformSlug(StrEnum):
    TWITTER = "twitter"
    INSTAGRAM = "instagram"
    FACEBOOK = "facebook"
    REDDIT = "reddit"


class LifecycleStatus(StrEnum):
    DISCOVERED = "DISCOVERED"
    CLASSIFIED = "CLASSIFIED"
    PLANNED = "PLANNED"
    AUTHORIZED = "AUTHORIZED"
    SUBMITTED = "SUBMITTED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    IN_PROGRESS = "IN_PROGRESS"
    PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    INCONCLUSIVE = "INCONCLUSIVE"
    EXEMPTED = "EXEMPTED"
    CANCELLED = "CANCELLED"
    NEEDS_USER_ACTION = "NEEDS_USER_ACTION"
    BLOCKED_BY_PLATFORM = "BLOCKED_BY_PLATFORM"


class LoginOutcome(StrEnum):
    LOGGED_IN = "LOGGED_IN"
    NEEDS_USER = "NEEDS_USER"
    FAILED = "FAILED"
    BLOCKED_BY_PLATFORM = "BLOCKED_BY_PLATFORM"
    UNVERIFIABLE = "UNVERIFIABLE"


class LoginResult(BaseModel):
    outcome: LoginOutcome
    reason: str | None = None
    url: str | None = None


class ContentType(StrEnum):
    PROFILE = "profile"
    POST = "post"
    COMMENT = "comment"
    MEDIA = "media"
    BIO_FIELD = "bio_field"


class MatchClassification(StrEnum):
    CONFIRMED_MATCH = "confirmed_match"
    POSSIBLE_MATCH = "possible_match"
    FALSE_POSITIVE = "false_positive"
    REQUIRES_USER_REVIEW = "requires_user_review"


class RemovalStrategy(StrEnum):
    BROWSER_SESSION = "browser_session"
    GUIDED_USER_ACTION = "guided_user_action"
    UNSUPPORTED = "unsupported"
    EXEMPTED = "exempted"
    SIMULATED = "simulated"


class PIICategory(StrEnum):
    PERSONAL_ID = "personal_identification_information"
    CONTACT = "contact_information"
    LOCATION = "location_information"
    MEDIA = "photographs_and_media"
    PROFESSIONAL = "professional_information"
    SOCIAL_ACTIVITY = "social_activity"
    PUBLIC_CONTENT = "public_comments_and_posts"
    OTHER_SENSITIVE = "other_sensitive_personal_information"


class ConsentActionType(StrEnum):
    VAULT_CREDENTIAL = "vault_credential"
    DISCOVERY = "discovery"
    CONTENT_REMOVAL = "content_removal"
    ACCOUNT_DELETION = "account_deletion"


class VerificationOutcome(StrEnum):
    CONFIRMED_REMOVED = "CONFIRMED_REMOVED"
    PUBLICLY_INACCESSIBLE = "PUBLICLY_INACCESSIBLE"
    REQUEST_ACKNOWLEDGED = "REQUEST_ACKNOWLEDGED"
    PROCESSING = "PROCESSING"
    STILL_PUBLICLY_AVAILABLE = "STILL_PUBLICLY_AVAILABLE"
    VISIBILITY_CHANGED = "VISIBILITY_CHANGED"
    INCONCLUSIVE = "INCONCLUSIVE"
    REJECTED = "REJECTED"
    EXEMPTED = "EXEMPTED"
    REQUIRES_USER_ACTION = "REQUIRES_USER_ACTION"


class ExecutionMode(StrEnum):
    BROWSER_SESSION = "browser_session"
    GUIDED_USER_ACTION = "guided_user_action"
    SIMULATED = "simulated"


class OperationType(StrEnum):
    DELETE_POST = "delete_post"
    DELETE_COMMENT = "delete_comment"
    DELETE_MEDIA = "delete_media"
    DELETE_ACCOUNT = "delete_account"


class IdentityProfileCreate(BaseModel):
    profile_label: str = Field(default="Primary Identity", min_length=1, max_length=100)
    full_name: str | None = Field(default=None, max_length=150)
    known_usernames: list[str] = Field(default_factory=list)
    known_profile_urls: list[str] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list, description="Hashed before persistence.")
    location_hints: list[str] = Field(default_factory=list)
    bio_keywords: list[str] = Field(default_factory=list)
    is_primary: bool = True


class IdentityProfileRead(BaseModel):
    id: UUID
    user_id: UUID
    profile_label: str
    full_name: str | None = None
    known_usernames: list[str]
    known_profile_urls: list[str]
    email_hashes: list[str]
    location_hints: list[str]
    bio_keywords: list[str]
    is_primary: bool
    created_at: datetime
    updated_at: datetime


class SocialPlatformRead(BaseModel):
    id: UUID
    slug: PlatformSlug
    display_name: str
    priority_order: int
    category: str
    capabilities_json: dict[str, Any]
    is_enabled: bool


class SessionImportRequest(BaseModel):
    storage_state: dict[str, Any] | str
    vault_consent_accepted: bool = Field(
        default=False,
        description="Explicit user consent for encrypted session state storage and isolated browser execution.",
    )
    consent_text_version: str = "2026-12-session-v1"


class ExtensionConnectCodeRequest(BaseModel):
    vault_consent_accepted: bool = Field(
        default=True,
        description="Explicit user consent for storing encrypted session cookies imported from the extension.",
    )
    consent_text_version: str = "2026-12-session-v1"


class ExtensionConnectCodeResponse(BaseModel):
    code: str
    platform: PlatformSlug
    expires_at: datetime


class ExtensionSessionImportRequest(BaseModel):
    code: str = Field(..., min_length=4, max_length=64)
    storage_state: dict[str, Any] | str


class SessionExportInstructionsRead(BaseModel):
    platform: PlatformSlug
    display_name: str
    required_cookies: list[str]
    allowed_domains: list[str]
    steps: list[str]


ConnectSessionStatus = Literal[
    "awaiting_login",
    "challenge_detected",
    "completed",
    "failed",
    "expired",
]


class VaultErrorCode(StrEnum):
    INTERACTIVE_BROWSER_UNAVAILABLE = "interactive_browser_unavailable"


class ConnectSessionStartRequest(BaseModel):
    vault_consent_accepted: bool = Field(
        default=False,
        description="Explicit user consent for opening an isolated login browser and storing encrypted session state.",
    )
    consent_text_version: str = "2026-12-session-v1"


class ConnectSessionStartResponse(BaseModel):
    flow_id: UUID
    platform: PlatformSlug
    login_url: str
    status: ConnectSessionStatus = "awaiting_login"
    expires_at: datetime
    detail: str = ""
    browser_channel: str | None = None
    internet_reachable: bool | None = None


class ConnectSessionStatusResponse(BaseModel):
    flow_id: UUID
    platform: PlatformSlug
    status: ConnectSessionStatus
    login_url: str
    expires_at: datetime
    detail: str = ""
    account_label: str | None = None
    session_expires_at: datetime | None = None
    expiry_source: str | None = None
    vault_status: "VaultAccountStatusRead | None" = None


class VaultAccountStatusRead(BaseModel):
    """Non-secret vault metadata safe for API/UI display."""

    id: UUID
    user_id: UUID
    platform_id: UUID
    platform_slug: PlatformSlug
    status: str
    daily_actions_count: int = 0
    profile_path: str | None = None
    session_expires_at: datetime | None = None
    expiry_source: str | None = None
    last_verified_at: datetime | None = None
    connection_state: str | None = None
    error_code: str | None = None
    created_at: datetime


class BrowserSessionRead(BaseModel):
    id: UUID
    user_id: UUID
    platform_id: UUID
    platform_slug: PlatformSlug | None = None
    profile_dir_name: str
    session_status: str
    challenge_reason: str | None = None
    challenge_url: str | None = None
    detected_at: datetime | None = None
    block_type: str | None = None
    cooldown_until: datetime | None = None
    consecutive_blocks: int = 0
    actions_executed_count: int = 0
    expires_at: datetime
    last_authenticated_at: datetime | None = None


class ChallengeSubmitRequest(BaseModel):
    code: str | None = Field(default=None, max_length=64)
    challenge_completed: bool = True


class CampaignCreate(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    target_platforms: list[PlatformSlug] = Field(min_length=1)
    is_simulation: bool = True
    live_platforms: list[PlatformSlug] = Field(default_factory=list)


class CampaignRead(BaseModel):
    id: UUID
    user_id: UUID
    title: str
    target_platforms: list[str]
    status: LifecycleStatus
    active_framework: AgentFramework
    is_simulation: bool
    summary_stats: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ConsentGrantRequest(BaseModel):
    campaign_id: UUID | None = None
    vault_id: UUID | None = None
    action_type: ConsentActionType
    footprint_ids: list[UUID] = Field(default_factory=list)
    approval_card_id: UUID | None = None
    consent_text_version: str = "2026-12-v1"
    confirmation_phrase: str | None = None
    expires_in_hours: int = Field(default=24, ge=1, le=720)


class ConsentRead(BaseModel):
    id: UUID
    user_id: UUID
    campaign_id: UUID | None = None
    vault_id: UUID | None = None
    approval_card_id: UUID | None = None
    action_type: ConsentActionType
    target_scope: dict[str, Any]
    consent_text_version: str
    confirmation_phrase_verified: bool
    granted_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None


class FootprintRead(BaseModel):
    id: UUID
    user_id: UUID
    campaign_id: UUID
    platform_id: UUID
    vault_id: UUID | None = None
    duplicate_of_id: UUID | None = None
    external_item_id: str | None = None
    content_type: ContentType
    source_url: str
    content_hash: str | None = None
    redacted_preview: str | None = None
    pii_categories: list[str]
    match_classification: MatchClassification
    confidence_score: float = Field(ge=0.0, le=1.0)
    removal_strategy: RemovalStrategy
    planned_actions: list[dict[str, Any]] = Field(default_factory=list)
    status: LifecycleStatus
    discovered_at: datetime
    updated_at: datetime


class DeletionRequestRead(BaseModel):
    id: UUID
    user_id: UUID
    campaign_id: UUID
    footprint_id: UUID | None = None
    consent_id: UUID
    vault_id: UUID | None = None
    execution_mode: ExecutionMode
    operation_type: OperationType
    idempotency_key: str
    external_request_id: str | None = None
    status: LifecycleStatus
    retry_count: int = 0
    next_retry_at: datetime | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    submitted_at: datetime | None = None
    updated_at: datetime


class VerificationResultRead(BaseModel):
    id: UUID
    user_id: UUID
    footprint_id: UUID
    deletion_request_id: UUID | None = None
    outcome: VerificationOutcome
    check_method: str
    http_status: int | None = None
    api_confirmed_absent: bool | None = None
    evidence_storage_path: str | None = None
    notes: str = ""
    checked_at: datetime
    last_verified_at: datetime | None = None
    attempts: int = 1
    next_check_at: datetime | None = None


class MessageRole(StrEnum):
    AGENT = "agent"
    USER = "user"
    SYSTEM = "system"


class MessageType(StrEnum):
    AGENT_QUESTION = "agent_question"
    USER_ANSWER = "user_answer"
    SECURE_ENTRY_LINK = "secure_entry_link"
    DISCOVERED_ITEM_CARD = "discovered_item_card"
    CHALLENGE_CARD = "challenge_card"
    APPROVAL_CARD = "approval_card"
    PROGRESS_UPDATE = "progress_update"
    RESULT = "result"


class CampaignMessageRead(BaseModel):
    id: UUID
    user_id: UUID
    campaign_id: UUID
    role: MessageRole
    message_type: MessageType
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class CreateThreadRequest(BaseModel):
    title: str = Field(default="New Privacy Campaign", min_length=1, max_length=160)
    target_platforms: list[PlatformSlug] = Field(default_factory=lambda: [PlatformSlug.TWITTER])
    initial_message: str | None = Field(default=None, max_length=2000)
    is_simulation: bool = True
    live_platforms: list[PlatformSlug] = Field(default_factory=list)


class CampaignModeUpdate(BaseModel):
    is_simulation: bool
    live_platforms: list[PlatformSlug] = Field(default_factory=list)


class PostMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    client_message_id: UUID | None = None
    is_simulation: bool | None = None
    live_platforms: list[PlatformSlug] | None = None


class ApproveCardRequest(BaseModel):
    campaign_id: UUID
    confirm_token: str = Field(min_length=16, max_length=256)
    footprint_ids: list[UUID] = Field(min_length=1)
    consent_text_version: str = "2026-12-v1"

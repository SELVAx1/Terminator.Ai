"""Data-access repositories supporting Supabase Postgres and offline test storage."""

from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any
from uuid import UUID, uuid4

from backend.schemas.domain import (
    AgentFramework,
    BrowserSessionRead,
    CampaignCreate,
    CampaignMessageRead,
    CampaignRead,
    ConsentActionType,
    ConsentGrantRequest,
    ConsentRead,
    ContentType,
    DeletionRequestRead,
    ExecutionMode,
    FootprintRead,
    IdentityProfileCreate,
    IdentityProfileRead,
    LifecycleStatus,
    MatchClassification,
    MessageRole,
    MessageType,
    OperationType,
    PlatformSlug,
    RemovalStrategy,
    SocialPlatformRead,
    VaultAccountStatusRead,
    VerificationOutcome,
    VerificationResultRead,
)
from backend.security.consent_guard import build_account_deletion_phrase
from backend.security.encryption import hash_identifier, sha256_text
from supabase import Client

DEFAULT_PLATFORMS: list[dict[str, Any]] = [
    {
        "id": "11111111-1111-4111-8111-111111111101",
        "slug": "twitter",
        "display_name": "Twitter (X)",
        "priority_order": 1,
        "category": "social_media",
        "capabilities_json": {
            "access_mode": "browser_session",
            "operations": {
                "profile_lookup": "BROWSER_SESSION",
                "own_post_discovery": "BROWSER_SESSION",
                "own_post_deletion": "BROWSER_SESSION",
                "account_deletion": "GUIDED_USER_ACTION",
            },
            "session_max_actions": 40,
        },
        "is_enabled": True,
    },
    {
        "id": "11111111-1111-4111-8111-111111111102",
        "slug": "instagram",
        "display_name": "Instagram",
        "priority_order": 2,
        "category": "social_media",
        "capabilities_json": {
            "access_mode": "browser_session",
            "operations": {
                "profile_lookup": "BROWSER_SESSION",
                "own_post_discovery": "BROWSER_SESSION",
                "own_post_deletion": "BROWSER_SESSION",
                "account_deletion": "GUIDED_USER_ACTION",
            },
            "session_max_actions": 40,
        },
        "is_enabled": True,
    },
    {
        "id": "11111111-1111-4111-8111-111111111103",
        "slug": "facebook",
        "display_name": "Facebook",
        "priority_order": 3,
        "category": "social_media",
        "capabilities_json": {
            "access_mode": "browser_session",
            "operations": {
                "profile_lookup": "BROWSER_SESSION",
                "own_post_discovery": "BROWSER_SESSION",
                "own_post_deletion": "BROWSER_SESSION",
                "account_deletion": "GUIDED_USER_ACTION",
            },
            "session_max_actions": 40,
        },
        "is_enabled": True,
    },
    {
        "id": "11111111-1111-4111-8111-111111111104",
        "slug": "reddit",
        "display_name": "Reddit",
        "priority_order": 4,
        "category": "social_media",
        "capabilities_json": {
            "access_mode": "browser_session",
            "operations": {
                "profile_lookup": "BROWSER_SESSION",
                "own_post_discovery": "BROWSER_SESSION",
                "own_post_deletion": "BROWSER_SESSION",
                "own_comment_deletion": "BROWSER_SESSION",
                "account_deletion": "GUIDED_USER_ACTION",
            },
            "session_max_actions": 40,
        },
        "is_enabled": True,
    },
]


class TerminatorRepository(ABC):
    """Repository interface isolating API/services from storage backend details."""

    @abstractmethod
    def list_platforms(self) -> list[SocialPlatformRead]:
        raise NotImplementedError

    @abstractmethod
    def get_platform_by_slug(self, slug: PlatformSlug) -> SocialPlatformRead | None:
        raise NotImplementedError

    @abstractmethod
    def list_identity_profiles(self, user_id: UUID) -> list[IdentityProfileRead]:
        raise NotImplementedError

    @abstractmethod
    def create_identity_profile(
        self, user_id: UUID, payload: IdentityProfileCreate
    ) -> IdentityProfileRead:
        raise NotImplementedError

    @abstractmethod
    def delete_identity_profile(self, user_id: UUID, profile_id: UUID) -> bool:
        raise NotImplementedError

    # Vault (Fernet-encrypted storageState only; zero passwords or TOTP seeds ever)
    @abstractmethod
    def upsert_session_vault(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        encrypted_session_state: str,
        session_expires_at: datetime | None = None,
        profile_path: str | None = None,
        last_verified_at: datetime | None = None,
        expiry_source: str | None = None,
    ) -> VaultAccountStatusRead:
        raise NotImplementedError

    @abstractmethod
    def get_session_ciphertext(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> tuple[UUID, str, datetime | None] | None:
        """Return (vault_id, encrypted_session_state, session_expires_at). Called ONLY inside CredentialProvider."""
        raise NotImplementedError

    @abstractmethod
    def get_vault_status(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> VaultAccountStatusRead | None:
        """Return non-secret vault metadata row for (user_id, platform_slug) if present."""
        raise NotImplementedError

    @abstractmethod
    def list_vault_statuses(self, user_id: UUID) -> list[VaultAccountStatusRead]:
        raise NotImplementedError

    @abstractmethod
    def list_active_persistent_profile_keys(self) -> set[tuple[str, str]]:
        """Return {(user_id_str, platform_slug_str)} for active unexpired vault rows."""
        raise NotImplementedError

    @abstractmethod
    def delete_vault_login(self, user_id: UUID, platform_slug: PlatformSlug) -> bool:
        raise NotImplementedError

    @abstractmethod
    def increment_vault_daily_actions(
        self, user_id: UUID, platform_slug: PlatformSlug, daily_cap: int
    ) -> int:
        raise NotImplementedError

    @abstractmethod
    def update_vault_status(
        self, user_id: UUID, platform_slug: PlatformSlug, status: str
    ) -> None:
        raise NotImplementedError

    # Browser sessions
    @abstractmethod
    def upsert_browser_session(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        profile_dir_name: str,
        session_status: str,
        expires_at: datetime,
        challenge_reason: str | None = None,
        challenge_url: str | None = None,
        detected_at: datetime | None = None,
        block_type: str | None = None,
        cooldown_until: datetime | None = None,
        consecutive_blocks: int | None = None,
        actions_executed_count: int | None = None,
        last_authenticated_at: datetime | None = None,
    ) -> BrowserSessionRead:
        raise NotImplementedError

    @abstractmethod
    def get_browser_session(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> BrowserSessionRead | None:
        raise NotImplementedError

    @abstractmethod
    def list_browser_sessions(self, user_id: UUID) -> list[BrowserSessionRead]:
        raise NotImplementedError

    # Campaigns, Footprints, Consents, Requests, Verification, Tasks, Audit
    @abstractmethod
    def list_campaigns(self, user_id: UUID) -> list[CampaignRead]:
        raise NotImplementedError

    @abstractmethod
    def get_campaign(self, user_id: UUID, campaign_id: UUID) -> CampaignRead | None:
        raise NotImplementedError

    @abstractmethod
    def create_campaign(
        self, user_id: UUID, payload: CampaignCreate, framework: AgentFramework
    ) -> CampaignRead:
        raise NotImplementedError

    @abstractmethod
    def update_campaign_status(
        self,
        user_id: UUID,
        campaign_id: UUID,
        status: LifecycleStatus,
        summary_stats: dict[str, Any] | None = None,
    ) -> CampaignRead | None:
        raise NotImplementedError

    @abstractmethod
    def update_campaign_mode(
        self,
        user_id: UUID,
        campaign_id: UUID,
        *,
        is_simulation: bool,
        live_platforms: list[PlatformSlug],
    ) -> CampaignRead | None:
        raise NotImplementedError

    @abstractmethod
    def update_campaign_platforms(
        self,
        user_id: UUID,
        campaign_id: UUID,
        target_platforms: list[PlatformSlug],
    ) -> CampaignRead | None:
        raise NotImplementedError

    @abstractmethod
    def update_campaign_summary_stats(
        self,
        user_id: UUID,
        campaign_id: UUID,
        updates: dict[str, Any],
    ) -> CampaignRead | None:
        raise NotImplementedError

    @abstractmethod
    def list_footprints(
        self, user_id: UUID, campaign_id: UUID | None = None
    ) -> list[FootprintRead]:
        raise NotImplementedError

    @abstractmethod
    def create_or_update_footprint(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        platform_id: UUID,
        vault_id: UUID | None,
        external_item_id: str | None,
        content_type: ContentType,
        source_url: str,
        content_hash: str | None,
        redacted_preview: str | None,
        pii_categories: list[str],
        match_classification: MatchClassification,
        confidence_score: float,
        removal_strategy: RemovalStrategy,
        planned_actions: list[dict[str, Any]] | None = None,
        status: LifecycleStatus = LifecycleStatus.DISCOVERED,
        duplicate_of_id: UUID | None = None,
    ) -> FootprintRead:
        raise NotImplementedError

    @abstractmethod
    def get_footprint(self, user_id: UUID, footprint_id: UUID) -> FootprintRead | None:
        raise NotImplementedError

    @abstractmethod
    def update_footprint_fields(
        self, user_id: UUID, footprint_id: UUID, updates: dict[str, Any]
    ) -> FootprintRead | None:
        raise NotImplementedError

    @abstractmethod
    def add_footprint_evidence(
        self,
        *,
        user_id: UUID,
        footprint_id: UUID,
        evidence_type: str,
        evidence_payload: dict[str, Any],
        sha256_digest: str,
        storage_path: str | None = None,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_footprint_evidence(
        self,
        user_id: UUID,
        footprint_id: UUID,
        *,
        evidence_type: str | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def grant_consent(
        self,
        user_id: UUID,
        payload: ConsentGrantRequest,
        platform_slug: PlatformSlug | None = None,
        account_label: str | None = None,
    ) -> ConsentRead:
        raise NotImplementedError

    @abstractmethod
    def list_consents(self, user_id: UUID, campaign_id: UUID | None = None) -> list[ConsentRead]:
        raise NotImplementedError

    @abstractmethod
    def get_consent(self, user_id: UUID, consent_id: UUID) -> ConsentRead | None:
        raise NotImplementedError

    @abstractmethod
    def revoke_vault_consents(self, user_id: UUID, vault_id: UUID) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_deletion_request_by_idempotency(
        self, user_id: UUID, idempotency_key: str
    ) -> DeletionRequestRead | None:
        raise NotImplementedError

    @abstractmethod
    def create_deletion_request(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID | None,
        consent_id: UUID,
        vault_id: UUID | None,
        execution_mode: ExecutionMode,
        operation_type: OperationType,
        idempotency_key: str,
        status: LifecycleStatus,
        external_request_id: str | None = None,
    ) -> DeletionRequestRead:
        raise NotImplementedError

    @abstractmethod
    def update_deletion_request(
        self, user_id: UUID, request_id: UUID, updates: dict[str, Any]
    ) -> DeletionRequestRead | None:
        raise NotImplementedError

    @abstractmethod
    def list_deletion_requests(
        self, user_id: UUID, campaign_id: UUID
    ) -> list[DeletionRequestRead]:
        raise NotImplementedError

    @abstractmethod
    def add_request_event(
        self,
        *,
        user_id: UUID,
        deletion_request_id: UUID,
        from_status: str | None,
        to_status: str,
        actor_type: str,
        event_payload: dict[str, Any] | None = None,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def add_verification_result(
        self,
        *,
        user_id: UUID,
        footprint_id: UUID,
        deletion_request_id: UUID | None,
        outcome: VerificationOutcome,
        check_method: str,
        http_status: int | None,
        api_confirmed_absent: bool | None,
        notes: str,
        next_check_at: datetime | None = None,
    ) -> VerificationResultRead:
        raise NotImplementedError

    @abstractmethod
    def list_verification_results(
        self, user_id: UUID, footprint_id: UUID
    ) -> list[VerificationResultRead]:
        raise NotImplementedError

    @abstractmethod
    def record_agent_task(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        framework: AgentFramework,
        agent_name: str,
        model_name: str,
        status: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        tool_calls_summary: list[dict[str, Any]] | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def list_agent_tasks(self, user_id: UUID, campaign_id: UUID) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def record_audit_log(
        self,
        *,
        user_id: UUID | None,
        actor_type: str,
        action: str,
        resource_type: str,
        decision: str,
        reason: str = "",
        resource_id: UUID | None = None,
        framework: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_audit_logs(self, user_id: UUID, limit: int = 50) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def create_campaign_message(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        role: MessageRole,
        message_type: MessageType,
        payload: dict[str, Any],
    ) -> CampaignMessageRead:
        raise NotImplementedError

    @abstractmethod
    def list_campaign_messages(
        self, user_id: UUID, campaign_id: UUID
    ) -> list[CampaignMessageRead]:
        raise NotImplementedError

    @abstractmethod
    def create_approval_token(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        raw_token: str,
        footprint_ids: list[UUID],
        expires_at: datetime,
        action_type: str = "content_removal",
    ) -> UUID:
        raise NotImplementedError

    @abstractmethod
    def get_approval_token(
        self,
        user_id: UUID,
        approval_card_id: UUID,
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    @abstractmethod
    def consume_approval_and_grant_consent(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        action_type: ConsentActionType,
        requested_footprint_ids: list[UUID],
        approval_card_id: UUID | None = None,
        raw_token: str | None = None,
        consent_text_version: str = "2026-12-v1",
        expires_in_hours: int = 24,
    ) -> ConsentRead | None:
        raise NotImplementedError

    @abstractmethod
    def consume_approval_token(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        raw_token: str,
        requested_footprint_ids: list[UUID],
        action_type: str = "content_removal",
    ) -> UUID | None:
        raise NotImplementedError

    # Durable live session heartbeats & row-per-call rate limits
    @abstractmethod
    def upsert_live_session(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        instance_id: str,
        profile_dir: str,
        status: str,
        heartbeat_at: datetime | None = None,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_live_sessions(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def reconcile_stale_live_sessions(
        self, *, stale_after_seconds: int = 90, now: datetime | None = None
    ) -> int:
        raise NotImplementedError

    @abstractmethod
    def record_rate_limit_call(
        self, user_id: str, platform_slug: str, called_at: datetime
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def count_rate_limit_calls(
        self, user_id: str, platform_slug: str, since: datetime
    ) -> int:
        raise NotImplementedError

    @abstractmethod
    def prune_rate_limit_calls(self, *, before: datetime) -> int:
        raise NotImplementedError

    @abstractmethod
    def get_rate_limit_cooldown(
        self, user_id: str, platform_slug: str
    ) -> datetime | None:
        raise NotImplementedError

    @abstractmethod
    def set_rate_limit_cooldown(
        self, user_id: str, platform_slug: str, cooldown_until: datetime
    ) -> datetime:
        raise NotImplementedError

    # Durable connect-session flow_state & cursor-replayable flow_events
    @abstractmethod
    def upsert_flow_state(
        self,
        *,
        flow_id: UUID,
        user_id: UUID,
        platform_slug: PlatformSlug,
        login_url: str,
        profile_dir: str,
        consent_text_version: str,
        campaign_id: UUID | None,
        status: str,
        detail: str,
        expires_at: datetime,
        account_label: str | None = None,
        session_expires_at: datetime | None = None,
        expiry_source: str | None = None,
        vault_status_json: dict[str, Any] | None = None,
        updated_at: datetime | None = None,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_flow_state(self, user_id: UUID, flow_id: UUID) -> dict[str, Any] | None:
        raise NotImplementedError

    @abstractmethod
    def reap_flow_states(
        self, *, now: datetime, terminal_retention: timedelta
    ) -> int:
        raise NotImplementedError

    @abstractmethod
    def append_flow_event(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        event_type: str,
        payload: dict[str, Any],
        created_at: datetime | None = None,
    ) -> int:
        raise NotImplementedError

    @abstractmethod
    def list_flow_events_since(
        self,
        user_id: UUID,
        campaign_id: UUID,
        *,
        after_id: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def prune_flow_events(self, *, before: datetime) -> int:
        raise NotImplementedError

    # Durable background execution jobs
    @abstractmethod
    def create_execution_job(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        consent_id: UUID,
        footprint_ids: list[UUID],
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def get_execution_job(self, user_id: UUID, job_id: UUID) -> dict[str, Any] | None:
        raise NotImplementedError

    @abstractmethod
    def update_execution_job(
        self, user_id: UUID, job_id: UUID, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    @abstractmethod
    def reconcile_orphaned_execution_jobs(
        self, reason: str = "Server restarted before job completed."
    ) -> int:
        raise NotImplementedError

    # Item 13: Per-account per-day destructive action counters (survive session/vault resets)
    @abstractmethod
    def get_daily_action_count(
        self, user_id: UUID, platform_slug: PlatformSlug, action_date: str | None = None
    ) -> int:
        raise NotImplementedError

    @abstractmethod
    def increment_daily_action_count(
        self,
        user_id: UUID,
        platform_slug: PlatformSlug,
        daily_cap: int,
        action_date: str | None = None,
    ) -> int:
        raise NotImplementedError

    # Chrome MV3 extension single-use connect codes (5-minute TTL, hashed at rest)
    @abstractmethod
    def create_extension_connect_code(
        self,
        *,
        code_hash: str,
        user_id: UUID,
        platform_slug: PlatformSlug,
        expires_at: datetime,
        consent_text_version: str = "2026-12-session-v1",
        campaign_id: UUID | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def consume_extension_connect_code(
        self,
        *,
        code_hash: str,
        platform_slug: PlatformSlug,
        now: datetime | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        raise NotImplementedError


class InMemoryRepository(TerminatorRepository):
    """In-memory repository for offline tests and local development."""

    def __init__(self) -> None:
        self.platforms = [SocialPlatformRead(**row) for row in DEFAULT_PLATFORMS]
        self.identity_profiles: dict[UUID, IdentityProfileRead] = {}
        self.vault_rows: dict[tuple[UUID, PlatformSlug], dict[str, Any]] = {}
        self.browser_sessions: dict[tuple[UUID, PlatformSlug], BrowserSessionRead] = {}
        self.campaigns: dict[UUID, CampaignRead] = {}
        self.footprints: dict[UUID, FootprintRead] = {}
        self.consents: dict[UUID, ConsentRead] = {}
        self.footprint_evidence: list[dict[str, Any]] = []
        self.deletion_requests: dict[UUID, DeletionRequestRead] = {}
        self.request_events: list[dict[str, Any]] = []
        self.verification_results: list[VerificationResultRead] = []
        self.agent_tasks: list[dict[str, Any]] = []
        self.audit_logs: list[dict[str, Any]] = []
        self.campaign_messages: list[CampaignMessageRead] = []
        self.approval_tokens: dict[str, dict[str, Any]] = {}
        self.approval_tokens_by_id: dict[UUID, dict[str, Any]] = {}
        self._approval_lock = Lock()
        self.live_sessions: dict[tuple[UUID, PlatformSlug], dict[str, Any]] = {}
        self.rate_limit_calls: list[dict[str, Any]] = []
        self.rate_limit_cooldowns: dict[tuple[str, str], datetime] = {}
        self.flow_states: dict[UUID, dict[str, Any]] = {}
        self.flow_events: list[dict[str, Any]] = []
        self._next_flow_event_id = 1
        self.execution_jobs: dict[UUID, dict[str, Any]] = {}
        self.daily_action_counters: dict[tuple[UUID, PlatformSlug, str], int] = {}
        self.extension_connect_codes: dict[str, dict[str, Any]] = {}
        self._runtime_lock = Lock()

    def list_platforms(self) -> list[SocialPlatformRead]:
        return sorted(self.platforms, key=lambda p: p.priority_order)

    def get_platform_by_slug(self, slug: PlatformSlug) -> SocialPlatformRead | None:
        return next((p for p in self.platforms if p.slug == slug), None)

    def list_identity_profiles(self, user_id: UUID) -> list[IdentityProfileRead]:
        return [p for p in self.identity_profiles.values() if p.user_id == user_id]

    def create_identity_profile(
        self, user_id: UUID, payload: IdentityProfileCreate
    ) -> IdentityProfileRead:
        now = datetime.now(UTC)
        profile = IdentityProfileRead(
            id=uuid4(),
            user_id=user_id,
            profile_label=payload.profile_label,
            full_name=payload.full_name,
            known_usernames=payload.known_usernames,
            known_profile_urls=payload.known_profile_urls,
            email_hashes=[hash_identifier(e) for e in payload.emails],
            location_hints=payload.location_hints,
            bio_keywords=payload.bio_keywords,
            is_primary=payload.is_primary,
            created_at=now,
            updated_at=now,
        )
        self.identity_profiles[profile.id] = profile
        return profile

    def delete_identity_profile(self, user_id: UUID, profile_id: UUID) -> bool:
        profile = self.identity_profiles.get(profile_id)
        if profile is None or profile.user_id != user_id:
            return False
        del self.identity_profiles[profile_id]
        return True

    def upsert_session_vault(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        encrypted_session_state: str,
        session_expires_at: datetime | None = None,
        profile_path: str | None = None,
        last_verified_at: datetime | None = None,
        expiry_source: str | None = None,
    ) -> VaultAccountStatusRead:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            raise ValueError(f"Unknown platform {platform_slug}")
        now = datetime.now(UTC)
        verified_ts = last_verified_at or now
        key = (user_id, platform_slug)
        existing = self.vault_rows.get(key)
        vault_id = existing["id"] if existing else uuid4()
        row = {
            "id": vault_id,
            "user_id": user_id,
            "platform_id": platform.id,
            "platform_slug": platform_slug,
            "encrypted_session_state": encrypted_session_state,
            "profile_path": profile_path,
            "session_expires_at": session_expires_at,
            "expiry_source": expiry_source,
            "status": "active",
            "daily_actions_count": existing["daily_actions_count"] if existing else 0,
            "daily_actions_reset_at": (
                existing["daily_actions_reset_at"] if existing else now + timedelta(days=1)
            ),
            "last_verified_at": verified_ts,
            "created_at": existing["created_at"] if existing else now,
        }
        self.vault_rows[key] = row
        return VaultAccountStatusRead(**row)

    def get_session_ciphertext(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> tuple[UUID, str, datetime | None] | None:
        row = self.vault_rows.get((user_id, platform_slug))
        if row is None or row["status"] == "disabled":
            return None
        return row["id"], row["encrypted_session_state"], row.get("session_expires_at")

    def get_vault_status(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> VaultAccountStatusRead | None:
        row = self.vault_rows.get((user_id, platform_slug))
        return VaultAccountStatusRead(**row) if row is not None else None

    def list_vault_statuses(self, user_id: UUID) -> list[VaultAccountStatusRead]:
        return [
            VaultAccountStatusRead(**row)
            for (uid, _), row in self.vault_rows.items()
            if uid == user_id
        ]

    def list_active_persistent_profile_keys(self) -> set[tuple[str, str]]:
        now = datetime.now(UTC)
        active: set[tuple[str, str]] = set()
        for (uid, plat), row in self.vault_rows.items():
            if row.get("status") != "active":
                continue
            exp = row.get("session_expires_at")
            if exp is not None:
                exp_dt = exp.replace(tzinfo=UTC) if exp.tzinfo is None else exp
                if exp_dt <= now:
                    continue
            active.add((str(uid), plat.value))
        return active

    def delete_vault_login(self, user_id: UUID, platform_slug: PlatformSlug) -> bool:
        removed = self.vault_rows.pop((user_id, platform_slug), None)
        self.browser_sessions.pop((user_id, platform_slug), None)
        if removed is not None:
            self.revoke_vault_consents(user_id, removed["id"])
        return removed is not None

    def increment_vault_daily_actions(
        self, user_id: UUID, platform_slug: PlatformSlug, daily_cap: int
    ) -> int:
        row = self.vault_rows.get((user_id, platform_slug))
        if row is None:
            return 0
        now = datetime.now(UTC)
        if row["daily_actions_reset_at"] <= now:
            row["daily_actions_count"] = 0
            row["daily_actions_reset_at"] = now + timedelta(days=1)
        if row["daily_actions_count"] >= daily_cap:
            raise PermissionError(f"Daily action cap ({daily_cap}) reached for {platform_slug.value}.")
        row["daily_actions_count"] += 1
        return row["daily_actions_count"]

    def update_vault_status(
        self, user_id: UUID, platform_slug: PlatformSlug, status: str
    ) -> None:
        row = self.vault_rows.get((user_id, platform_slug))
        if row is not None:
            row["status"] = status
            if status == "active":
                row["last_verified_at"] = datetime.now(UTC)

    def upsert_browser_session(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        profile_dir_name: str,
        session_status: str,
        expires_at: datetime,
        challenge_reason: str | None = None,
        challenge_url: str | None = None,
        detected_at: datetime | None = None,
        block_type: str | None = None,
        cooldown_until: datetime | None = None,
        consecutive_blocks: int | None = None,
        actions_executed_count: int | None = None,
        last_authenticated_at: datetime | None = None,
    ) -> BrowserSessionRead:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            raise ValueError(f"Unknown platform {platform_slug}")
        key = (user_id, platform_slug)
        existing = self.browser_sessions.get(key)
        sess = BrowserSessionRead(
            id=existing.id if existing else uuid4(),
            user_id=user_id,
            platform_id=platform.id,
            platform_slug=platform_slug,
            profile_dir_name=profile_dir_name,
            session_status=session_status,
            challenge_reason=challenge_reason,
            challenge_url=challenge_url,
            detected_at=(
                detected_at
                if detected_at is not None or session_status != "blocked"
                else (existing.detected_at if existing else None)
            ),
            block_type=(
                block_type
                if block_type is not None or session_status != "blocked"
                else (existing.block_type if existing else None)
            ),
            cooldown_until=(
                cooldown_until
                if cooldown_until is not None or session_status != "blocked"
                else (existing.cooldown_until if existing else None)
            ),
            consecutive_blocks=(
                consecutive_blocks
                if consecutive_blocks is not None
                else (existing.consecutive_blocks if existing else 0)
            ),
            actions_executed_count=(
                actions_executed_count
                if actions_executed_count is not None
                else (existing.actions_executed_count if existing else 0)
            ),
            expires_at=expires_at,
            last_authenticated_at=(
                last_authenticated_at
                or (existing.last_authenticated_at if existing else None)
            ),
        )
        self.browser_sessions[key] = sess
        return sess

    def get_browser_session(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> BrowserSessionRead | None:
        return self.browser_sessions.get((user_id, platform_slug))

    def list_browser_sessions(self, user_id: UUID) -> list[BrowserSessionRead]:
        return [
            sess for (uid, _), sess in self.browser_sessions.items() if uid == user_id
        ]

    def list_campaigns(self, user_id: UUID) -> list[CampaignRead]:
        return sorted(
            [c for c in self.campaigns.values() if c.user_id == user_id],
            key=lambda c: c.created_at,
            reverse=True,
        )

    def get_campaign(self, user_id: UUID, campaign_id: UUID) -> CampaignRead | None:
        campaign = self.campaigns.get(campaign_id)
        if campaign is None or campaign.user_id != user_id:
            return None
        return campaign

    def create_campaign(
        self, user_id: UUID, payload: CampaignCreate, framework: AgentFramework
    ) -> CampaignRead:
        now = datetime.now(UTC)
        if "live_platforms" in payload.model_fields_set:
            stats = {"live_platforms": [p.value for p in payload.live_platforms]}
        else:
            stats = {}
        campaign = CampaignRead(
            id=uuid4(),
            user_id=user_id,
            title=payload.title,
            target_platforms=[p.value for p in payload.target_platforms],
            status=LifecycleStatus.DISCOVERED,
            active_framework=framework,
            is_simulation=payload.is_simulation,
            summary_stats=stats,
            started_at=now,
            created_at=now,
            updated_at=now,
        )
        self.campaigns[campaign.id] = campaign
        return campaign

    def update_campaign_mode(
        self,
        user_id: UUID,
        campaign_id: UUID,
        *,
        is_simulation: bool,
        live_platforms: list[PlatformSlug],
    ) -> CampaignRead | None:
        campaign = self.get_campaign(user_id, campaign_id)
        if campaign is None:
            return None
        campaign.is_simulation = is_simulation
        stats = dict(campaign.summary_stats or {})
        stats["live_platforms"] = [p.value for p in live_platforms] if not is_simulation else []
        campaign.summary_stats = stats
        campaign.updated_at = datetime.now(UTC)
        return campaign

    def update_campaign_platforms(
        self,
        user_id: UUID,
        campaign_id: UUID,
        target_platforms: list[PlatformSlug],
    ) -> CampaignRead | None:
        campaign = self.get_campaign(user_id, campaign_id)
        if campaign is None or not target_platforms:
            return None
        campaign.target_platforms = [p.value for p in target_platforms]
        campaign.updated_at = datetime.now(UTC)
        return campaign

    def update_campaign_summary_stats(
        self,
        user_id: UUID,
        campaign_id: UUID,
        updates: dict[str, Any],
    ) -> CampaignRead | None:
        campaign = self.get_campaign(user_id, campaign_id)
        if campaign is None:
            return None
        stats = dict(campaign.summary_stats or {})
        for k, v in updates.items():
            if v is None:
                stats.pop(k, None)
            else:
                stats[k] = v
        campaign.summary_stats = stats
        campaign.updated_at = datetime.now(UTC)
        return campaign

    def update_campaign_status(
        self,
        user_id: UUID,
        campaign_id: UUID,
        status: LifecycleStatus,
        summary_stats: dict[str, Any] | None = None,
    ) -> CampaignRead | None:
        campaign = self.get_campaign(user_id, campaign_id)
        if campaign is None:
            return None
        updates: dict[str, Any] = {"status": status, "updated_at": datetime.now(UTC)}
        if summary_stats is not None:
            merged = dict(campaign.summary_stats or {})
            merged.update(summary_stats)
            updates["summary_stats"] = merged
        if status == LifecycleStatus.VERIFIED:
            updates["completed_at"] = datetime.now(UTC)
        updated = campaign.model_copy(update=updates)
        self.campaigns[campaign_id] = updated
        return updated

    def list_footprints(
        self, user_id: UUID, campaign_id: UUID | None = None
    ) -> list[FootprintRead]:
        return [
            f
            for f in self.footprints.values()
            if f.user_id == user_id and (campaign_id is None or f.campaign_id == campaign_id)
        ]

    def create_or_update_footprint(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        platform_id: UUID,
        vault_id: UUID | None,
        external_item_id: str | None,
        content_type: ContentType,
        source_url: str,
        content_hash: str | None,
        redacted_preview: str | None,
        pii_categories: list[str],
        match_classification: MatchClassification,
        confidence_score: float,
        removal_strategy: RemovalStrategy,
        planned_actions: list[dict[str, Any]] | None = None,
        status: LifecycleStatus = LifecycleStatus.DISCOVERED,
        duplicate_of_id: UUID | None = None,
    ) -> FootprintRead:
        now = datetime.now(UTC)
        existing = (
            next(
                (
                    f
                    for f in self.footprints.values()
                    if f.campaign_id == campaign_id
                    and f.platform_id == platform_id
                    and f.external_item_id == external_item_id
                ),
                None,
            )
            if external_item_id
            else None
        )
        fp = FootprintRead(
            id=existing.id if existing else uuid4(),
            user_id=user_id,
            campaign_id=campaign_id,
            platform_id=platform_id,
            vault_id=vault_id or (existing.vault_id if existing else None),
            duplicate_of_id=duplicate_of_id,
            external_item_id=external_item_id,
            content_type=content_type,
            source_url=source_url,
            content_hash=content_hash,
            redacted_preview=redacted_preview,
            pii_categories=pii_categories,
            match_classification=match_classification,
            confidence_score=confidence_score,
            removal_strategy=removal_strategy,
            planned_actions=planned_actions or [],
            status=status,
            discovered_at=existing.discovered_at if existing else now,
            updated_at=now,
        )
        self.footprints[fp.id] = fp
        return fp

    def get_footprint(self, user_id: UUID, footprint_id: UUID) -> FootprintRead | None:
        fp = self.footprints.get(footprint_id)
        if fp is None or fp.user_id != user_id:
            return None
        return fp

    def update_footprint_fields(
        self, user_id: UUID, footprint_id: UUID, updates: dict[str, Any]
    ) -> FootprintRead | None:
        fp = self.get_footprint(user_id, footprint_id)
        if fp is None:
            return None
        updated = fp.model_copy(update={**updates, "updated_at": datetime.now(UTC)})
        self.footprints[footprint_id] = updated
        return updated

    def add_footprint_evidence(
        self,
        *,
        user_id: UUID,
        footprint_id: UUID,
        evidence_type: str,
        evidence_payload: dict[str, Any],
        sha256_digest: str,
        storage_path: str | None = None,
    ) -> None:
        self.footprint_evidence.append(
            {
                "id": str(uuid4()),
                "user_id": str(user_id),
                "footprint_id": str(footprint_id),
                "evidence_type": evidence_type,
                "storage_path": storage_path,
                "evidence_payload": evidence_payload,
                "sha256_digest": sha256_digest,
                "collected_at": datetime.now(UTC).isoformat(),
            }
        )

    def list_footprint_evidence(
        self,
        user_id: UUID,
        footprint_id: UUID,
        *,
        evidence_type: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            row
            for row in self.footprint_evidence
            if row.get("user_id") == str(user_id)
            and row.get("footprint_id") == str(footprint_id)
            and (evidence_type is None or row.get("evidence_type") == evidence_type)
        ]

    def grant_consent(
        self,
        user_id: UUID,
        payload: ConsentGrantRequest,
        platform_slug: PlatformSlug | None = None,
        account_label: str | None = None,
    ) -> ConsentRead:
        now = datetime.now(UTC)
        phrase_verified = False
        if payload.action_type == "account_deletion" and platform_slug and account_label:
            expected = build_account_deletion_phrase(platform_slug.value, account_label)
            phrase_verified = (payload.confirmation_phrase or "").strip() == expected

        consent = ConsentRead(
            id=uuid4(),
            user_id=user_id,
            campaign_id=payload.campaign_id,
            vault_id=payload.vault_id,
            approval_card_id=payload.approval_card_id,
            action_type=payload.action_type,
            target_scope={"footprint_ids": [str(fid) for fid in payload.footprint_ids]},
            consent_text_version=payload.consent_text_version,
            confirmation_phrase_verified=phrase_verified,
            granted_at=now,
            expires_at=now + timedelta(hours=payload.expires_in_hours),
            revoked_at=None,
        )
        self.consents[consent.id] = consent
        return consent

    def list_consents(self, user_id: UUID, campaign_id: UUID | None = None) -> list[ConsentRead]:
        return [
            c
            for c in self.consents.values()
            if c.user_id == user_id and (campaign_id is None or c.campaign_id == campaign_id)
        ]

    def get_consent(self, user_id: UUID, consent_id: UUID) -> ConsentRead | None:
        c = self.consents.get(consent_id)
        if c is None or c.user_id != user_id:
            return None
        return c

    def revoke_vault_consents(self, user_id: UUID, vault_id: UUID) -> None:
        now = datetime.now(UTC)
        for cid, c in list(self.consents.items()):
            if c.user_id == user_id and c.vault_id == vault_id and c.revoked_at is None:
                self.consents[cid] = c.model_copy(update={"revoked_at": now})

    def get_deletion_request_by_idempotency(
        self, user_id: UUID, idempotency_key: str
    ) -> DeletionRequestRead | None:
        return next(
            (
                r
                for r in self.deletion_requests.values()
                if r.user_id == user_id and r.idempotency_key == idempotency_key
            ),
            None,
        )

    def create_deletion_request(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID | None,
        consent_id: UUID,
        vault_id: UUID | None,
        execution_mode: ExecutionMode,
        operation_type: OperationType,
        idempotency_key: str,
        status: LifecycleStatus,
        external_request_id: str | None = None,
    ) -> DeletionRequestRead:
        now = datetime.now(UTC)
        req = DeletionRequestRead(
            id=uuid4(),
            user_id=user_id,
            campaign_id=campaign_id,
            footprint_id=footprint_id,
            consent_id=consent_id,
            vault_id=vault_id,
            execution_mode=execution_mode,
            operation_type=operation_type,
            idempotency_key=idempotency_key,
            external_request_id=external_request_id,
            status=status,
            submitted_at=now if status == LifecycleStatus.SUBMITTED else None,
            updated_at=now,
        )
        self.deletion_requests[req.id] = req
        return req

    def update_deletion_request(
        self, user_id: UUID, request_id: UUID, updates: dict[str, Any]
    ) -> DeletionRequestRead | None:
        req = self.deletion_requests.get(request_id)
        if req is None or req.user_id != user_id:
            return None
        updated = req.model_copy(update={**updates, "updated_at": datetime.now(UTC)})
        self.deletion_requests[request_id] = updated
        return updated

    def list_deletion_requests(
        self, user_id: UUID, campaign_id: UUID
    ) -> list[DeletionRequestRead]:
        return [
            r
            for r in self.deletion_requests.values()
            if r.user_id == user_id and r.campaign_id == campaign_id
        ]

    def add_request_event(
        self,
        *,
        user_id: UUID,
        deletion_request_id: UUID,
        from_status: str | None,
        to_status: str,
        actor_type: str,
        event_payload: dict[str, Any] | None = None,
    ) -> None:
        self.request_events.append(
            {
                "id": str(uuid4()),
                "user_id": str(user_id),
                "deletion_request_id": str(deletion_request_id),
                "from_status": from_status,
                "to_status": to_status,
                "actor_type": actor_type,
                "event_payload": event_payload or {},
                "created_at": datetime.now(UTC).isoformat(),
            }
        )

    def add_verification_result(
        self,
        *,
        user_id: UUID,
        footprint_id: UUID,
        deletion_request_id: UUID | None,
        outcome: VerificationOutcome,
        check_method: str,
        http_status: int | None,
        api_confirmed_absent: bool | None,
        notes: str,
        next_check_at: datetime | None = None,
    ) -> VerificationResultRead:
        now = datetime.now(UTC)
        for idx, existing in enumerate(self.verification_results):
            if existing.user_id == user_id and existing.footprint_id == footprint_id:
                updated = existing.model_copy(
                    update={
                        "deletion_request_id": deletion_request_id,
                        "outcome": outcome,
                        "check_method": check_method,
                        "http_status": http_status,
                        "api_confirmed_absent": api_confirmed_absent,
                        "notes": notes,
                        "last_verified_at": now,
                        "attempts": existing.attempts + 1,
                        "next_check_at": next_check_at,
                    }
                )
                self.verification_results[idx] = updated
                return updated
        res = VerificationResultRead(
            id=uuid4(),
            user_id=user_id,
            footprint_id=footprint_id,
            deletion_request_id=deletion_request_id,
            outcome=outcome,
            check_method=check_method,
            http_status=http_status,
            api_confirmed_absent=api_confirmed_absent,
            notes=notes,
            checked_at=now,
            last_verified_at=now,
            attempts=1,
            next_check_at=next_check_at,
        )
        self.verification_results.append(res)
        return res

    def list_verification_results(
        self, user_id: UUID, footprint_id: UUID
    ) -> list[VerificationResultRead]:
        return [
            v
            for v in self.verification_results
            if v.user_id == user_id and v.footprint_id == footprint_id
        ]

    def record_agent_task(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        framework: AgentFramework,
        agent_name: str,
        model_name: str,
        status: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        tool_calls_summary: list[dict[str, Any]] | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        row = {
            "id": str(uuid4()),
            "user_id": str(user_id),
            "campaign_id": str(campaign_id),
            "framework": framework.value,
            "agent_name": agent_name,
            "model_name": model_name,
            "status": status,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "latency_ms": latency_ms,
            "tool_calls_summary": tool_calls_summary or [],
            "error_message": error_message,
            "started_at": now,
            "completed_at": now if status in ("completed", "failed") else None,
        }
        self.agent_tasks.append(row)
        return row

    def list_agent_tasks(self, user_id: UUID, campaign_id: UUID) -> list[dict[str, Any]]:
        return [
            t
            for t in self.agent_tasks
            if t["user_id"] == str(user_id) and t["campaign_id"] == str(campaign_id)
        ]

    def record_audit_log(
        self,
        *,
        user_id: UUID | None,
        actor_type: str,
        action: str,
        resource_type: str,
        decision: str,
        reason: str = "",
        resource_id: UUID | None = None,
        framework: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.audit_logs.append(
            {
                "id": str(uuid4()),
                "user_id": str(user_id) if user_id else None,
                "actor_type": actor_type,
                "framework": framework,
                "action": action,
                "resource_type": resource_type,
                "resource_id": str(resource_id) if resource_id else None,
                "decision": decision,
                "reason": reason,
                "metadata": metadata or {},
                "created_at": datetime.now(UTC).isoformat(),
            }
        )

    def list_audit_logs(self, user_id: UUID, limit: int = 50) -> list[dict[str, Any]]:
        uid = str(user_id)
        items = [row for row in self.audit_logs if row.get("user_id") == uid]
        return list(reversed(items[-limit:]))

    def create_campaign_message(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        role: MessageRole,
        message_type: MessageType,
        payload: dict[str, Any],
    ) -> CampaignMessageRead:
        msg = CampaignMessageRead(
            id=uuid4(),
            user_id=user_id,
            campaign_id=campaign_id,
            role=role,
            message_type=message_type,
            payload=payload,
            created_at=datetime.now(UTC),
        )
        self.campaign_messages.append(msg)
        return msg

    def list_campaign_messages(
        self, user_id: UUID, campaign_id: UUID
    ) -> list[CampaignMessageRead]:
        return [
            m
            for m in self.campaign_messages
            if m.user_id == user_id and m.campaign_id == campaign_id
        ]

    def create_approval_token(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        raw_token: str,
        footprint_ids: list[UUID],
        expires_at: datetime,
        action_type: str = "content_removal",
    ) -> UUID:
        token_id = uuid4()
        token_hash = sha256_text(raw_token)
        rec = {
            "id": token_id,
            "user_id": user_id,
            "campaign_id": campaign_id,
            "action_type": action_type,
            "footprint_ids": {str(fid) for fid in footprint_ids},
            "expires_at": expires_at,
            "consumed_at": None,
            "used_at": None,
        }
        with self._approval_lock:
            self.approval_tokens[token_hash] = rec
            self.approval_tokens_by_id[token_id] = rec
        return token_id

    def get_approval_token(
        self,
        user_id: UUID,
        approval_card_id: UUID,
    ) -> dict[str, Any] | None:
        rec = self.approval_tokens_by_id.get(approval_card_id)
        if rec is None or rec["user_id"] != user_id:
            return None
        return dict(rec)

    def consume_approval_and_grant_consent(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        action_type: ConsentActionType,
        requested_footprint_ids: list[UUID],
        approval_card_id: UUID | None = None,
        raw_token: str | None = None,
        consent_text_version: str = "2026-12-v1",
        expires_in_hours: int = 24,
    ) -> ConsentRead | None:
        req_set = {str(fid) for fid in requested_footprint_ids}
        if not req_set or (approval_card_id is None and raw_token is None):
            return None

        with self._approval_lock:
            rec: dict[str, Any] | None = None
            if approval_card_id is not None:
                rec = self.approval_tokens_by_id.get(approval_card_id)
                if rec is not None and raw_token is not None:
                    by_hash = self.approval_tokens.get(sha256_text(raw_token))
                    if by_hash is not rec:
                        return None
            elif raw_token is not None:
                rec = self.approval_tokens.get(sha256_text(raw_token))

            if rec is None:
                return None

            now = datetime.now(UTC)
            if (
                rec["user_id"] != user_id
                or rec["campaign_id"] != campaign_id
                or rec.get("action_type", "content_removal") != action_type.value
                or rec.get("consumed_at") is not None
                or rec.get("used_at") is not None
                or rec["expires_at"] <= now
                or rec["footprint_ids"] != req_set
            ):
                return None

            # Enforce unique(approval_card_id) constraint atomically before committing consume
            token_id = rec["id"]
            if any(c.approval_card_id == token_id for c in self.consents.values()):
                return None

            rec["consumed_at"] = now
            rec["used_at"] = now
            try:
                consent = ConsentRead(
                    id=uuid4(),
                    user_id=user_id,
                    campaign_id=campaign_id,
                    vault_id=None,
                    approval_card_id=token_id,
                    action_type=action_type,
                    target_scope={"footprint_ids": sorted(req_set)},
                    consent_text_version=consent_text_version,
                    confirmation_phrase_verified=False,
                    granted_at=now,
                    expires_at=now + timedelta(hours=expires_in_hours),
                    revoked_at=None,
                )
                self.consents[consent.id] = consent
                return consent
            except Exception:
                rec["consumed_at"] = None
                rec["used_at"] = None
                raise

    def consume_approval_token(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        raw_token: str,
        requested_footprint_ids: list[UUID],
        action_type: str = "content_removal",
    ) -> UUID | None:
        token_hash = sha256_text(raw_token)
        req_set = {str(fid) for fid in requested_footprint_ids}
        if not req_set:
            return None
        with self._approval_lock:
            rec = self.approval_tokens.get(token_hash)
            if rec is None:
                return None
            now = datetime.now(UTC)
            if (
                rec["user_id"] != user_id
                or rec["campaign_id"] != campaign_id
                or rec.get("action_type", "content_removal") != action_type
                or rec.get("consumed_at") is not None
                or rec.get("used_at") is not None
                or rec["expires_at"] <= now
                or rec["footprint_ids"] != req_set
            ):
                return None
            rec["consumed_at"] = now
            rec["used_at"] = now
            return rec["id"]

    def upsert_live_session(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        instance_id: str,
        profile_dir: str,
        status: str,
        heartbeat_at: datetime | None = None,
    ) -> None:
        hb = heartbeat_at or datetime.now(UTC)
        with self._runtime_lock:
            existing = self.live_sessions.get((user_id, platform_slug))
            self.live_sessions[(user_id, platform_slug)] = {
                "user_id": user_id,
                "platform_slug": platform_slug,
                "instance_id": instance_id,
                "profile_dir": profile_dir,
                "status": status,
                "started_at": existing["started_at"] if existing and status == "live" else hb,
                "heartbeat_at": hb,
                "disconnected_at": None if status == "live" else hb,
            }

    def list_live_sessions(self) -> list[dict[str, Any]]:
        with self._runtime_lock:
            return [dict(r) for r in self.live_sessions.values()]

    def reconcile_stale_live_sessions(
        self, *, stale_after_seconds: int = 90, now: datetime | None = None
    ) -> int:
        check_time = now or datetime.now(UTC)
        cutoff = check_time - timedelta(seconds=stale_after_seconds)
        reclaimed = 0
        with self._runtime_lock:
            for row in self.live_sessions.values():
                if row["status"] != "live":
                    continue
                hb = row["heartbeat_at"]
                hb_utc = hb.replace(tzinfo=UTC) if hb.tzinfo is None else hb
                if hb_utc < cutoff:
                    row["status"] = "disconnected"
                    row["disconnected_at"] = check_time
                    reclaimed += 1
        return reclaimed

    def record_rate_limit_call(
        self, user_id: str, platform_slug: str, called_at: datetime
    ) -> None:
        with self._runtime_lock:
            self.rate_limit_calls.append(
                {
                    "user_id": user_id,
                    "platform_slug": platform_slug,
                    "called_at": called_at,
                }
            )

    def count_rate_limit_calls(
        self, user_id: str, platform_slug: str, since: datetime
    ) -> int:
        with self._runtime_lock:
            return sum(
                1
                for r in self.rate_limit_calls
                if r["user_id"] == user_id
                and r["platform_slug"] == platform_slug
                and r["called_at"] >= since
            )

    def prune_rate_limit_calls(self, *, before: datetime) -> int:
        with self._runtime_lock:
            kept = [r for r in self.rate_limit_calls if r["called_at"] >= before]
            removed = len(self.rate_limit_calls) - len(kept)
            self.rate_limit_calls = kept
            return removed

    def get_rate_limit_cooldown(
        self, user_id: str, platform_slug: str
    ) -> datetime | None:
        with self._runtime_lock:
            return self.rate_limit_cooldowns.get((user_id, platform_slug))

    def set_rate_limit_cooldown(
        self, user_id: str, platform_slug: str, cooldown_until: datetime
    ) -> datetime:
        with self._runtime_lock:
            key = (user_id, platform_slug)
            existing = self.rate_limit_cooldowns.get(key)
            effective = max(existing, cooldown_until) if existing else cooldown_until
            self.rate_limit_cooldowns[key] = effective
            return effective

    def upsert_flow_state(
        self,
        *,
        flow_id: UUID,
        user_id: UUID,
        platform_slug: PlatformSlug,
        login_url: str,
        profile_dir: str,
        consent_text_version: str,
        campaign_id: UUID | None,
        status: str,
        detail: str,
        expires_at: datetime,
        account_label: str | None = None,
        session_expires_at: datetime | None = None,
        expiry_source: str | None = None,
        vault_status_json: dict[str, Any] | None = None,
        updated_at: datetime | None = None,
    ) -> None:
        with self._runtime_lock:
            self.flow_states[flow_id] = {
                "flow_id": flow_id,
                "user_id": user_id,
                "platform_slug": platform_slug,
                "login_url": login_url,
                "profile_dir": profile_dir,
                "consent_text_version": consent_text_version,
                "campaign_id": campaign_id,
                "status": status,
                "detail": detail,
                "account_label": account_label,
                "session_expires_at": session_expires_at,
                "expiry_source": expiry_source,
                "vault_status_json": vault_status_json,
                "expires_at": expires_at,
                "updated_at": updated_at or datetime.now(UTC),
            }

    def get_flow_state(self, user_id: UUID, flow_id: UUID) -> dict[str, Any] | None:
        with self._runtime_lock:
            rec = self.flow_states.get(flow_id)
            if rec is None or rec["user_id"] != user_id:
                return None
            return dict(rec)

    def reap_flow_states(
        self, *, now: datetime, terminal_retention: timedelta
    ) -> int:
        changed = 0
        cutoff = now - terminal_retention
        with self._runtime_lock:
            to_delete: list[UUID] = []
            for fid, rec in self.flow_states.items():
                if rec["status"] in ("awaiting_login", "challenge_detected") and rec["expires_at"] <= now:
                    rec["status"] = "expired"
                    rec["detail"] = "Flow expired before login completed."
                    rec["updated_at"] = now
                    changed += 1
                elif rec["status"] in ("completed", "failed", "expired") and rec["updated_at"] <= cutoff:
                    to_delete.append(fid)
            for fid in to_delete:
                self.flow_states.pop(fid, None)
                changed += 1
        return changed

    def append_flow_event(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        event_type: str,
        payload: dict[str, Any],
        created_at: datetime | None = None,
    ) -> int:
        with self._runtime_lock:
            eid = self._next_flow_event_id
            self._next_flow_event_id += 1
            self.flow_events.append(
                {
                    "id": eid,
                    "user_id": user_id,
                    "campaign_id": campaign_id,
                    "event_type": event_type,
                    "payload": dict(payload),
                    "created_at": created_at or datetime.now(UTC),
                }
            )
            return eid

    def list_flow_events_since(
        self,
        user_id: UUID,
        campaign_id: UUID,
        *,
        after_id: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        with self._runtime_lock:
            rows = [
                dict(r)
                for r in self.flow_events
                if r["user_id"] == user_id
                and r["campaign_id"] == campaign_id
                and int(r["id"]) > after_id
            ]
        return rows[: max(1, min(limit, 500))]

    def prune_flow_events(self, *, before: datetime) -> int:
        with self._runtime_lock:
            kept = [r for r in self.flow_events if r["created_at"] >= before]
            removed = len(self.flow_events) - len(kept)
            self.flow_events = kept
            return removed

    def create_execution_job(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        consent_id: UUID,
        footprint_ids: list[UUID],
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        job_id = uuid4()
        rec: dict[str, Any] = {
            "id": str(job_id),
            "user_id": str(user_id),
            "campaign_id": str(campaign_id),
            "consent_id": str(consent_id),
            "status": "queued",
            "total_items": len(footprint_ids),
            "processed_items": 0,
            "attempt_count": 0,
            "last_error": None,
            "pause_reason": None,
            "footprint_ids": [str(fid) for fid in footprint_ids],
            "result_summary": None,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
        with self._runtime_lock:
            self.execution_jobs[job_id] = rec
        return dict(rec)

    def get_execution_job(self, user_id: UUID, job_id: UUID) -> dict[str, Any] | None:
        key = job_id if isinstance(job_id, UUID) else UUID(str(job_id))
        with self._runtime_lock:
            rec = self.execution_jobs.get(key)
            if rec is None or rec["user_id"] != str(user_id):
                return None
            return dict(rec)

    def update_execution_job(
        self, user_id: UUID, job_id: UUID, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        key = job_id if isinstance(job_id, UUID) else UUID(str(job_id))
        with self._runtime_lock:
            rec = self.execution_jobs.get(key)
            if rec is None or rec["user_id"] != str(user_id):
                return None
            rec.update(updates)
            rec["updated_at"] = datetime.now(UTC).isoformat()
            return dict(rec)

    def reconcile_orphaned_execution_jobs(
        self, reason: str = "Server restarted before job completed."
    ) -> int:
        now_iso = datetime.now(UTC).isoformat()
        count = 0
        with self._runtime_lock:
            for rec in self.execution_jobs.values():
                if rec.get("status") in ("queued", "running"):
                    rec["status"] = "failed"
                    rec["last_error"] = reason
                    rec["updated_at"] = now_iso
                    count += 1
        return count

    def get_daily_action_count(
        self, user_id: UUID, platform_slug: PlatformSlug, action_date: str | None = None
    ) -> int:
        day = action_date or datetime.now(UTC).date().isoformat()
        with self._runtime_lock:
            return self.daily_action_counters.get((user_id, platform_slug, day), 0)

    def increment_daily_action_count(
        self,
        user_id: UUID,
        platform_slug: PlatformSlug,
        daily_cap: int,
        action_date: str | None = None,
    ) -> int:
        day = action_date or datetime.now(UTC).date().isoformat()
        key = (user_id, platform_slug, day)
        with self._runtime_lock:
            current = self.daily_action_counters.get(key, 0)
            if current >= daily_cap:
                return -1
            new_count = current + 1
            self.daily_action_counters[key] = new_count
            return new_count

    def create_extension_connect_code(
        self,
        *,
        code_hash: str,
        user_id: UUID,
        platform_slug: PlatformSlug,
        expires_at: datetime,
        consent_text_version: str = "2026-12-session-v1",
        campaign_id: UUID | None = None,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "id": uuid4(),
            "code_hash": code_hash,
            "user_id": user_id,
            "platform_slug": platform_slug.value,
            "consent_text_version": consent_text_version,
            "campaign_id": campaign_id,
            "expires_at": expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC),
            "consumed_at": None,
            "created_at": datetime.now(UTC),
        }
        with self._runtime_lock:
            self.extension_connect_codes[code_hash] = rec
        return dict(rec)

    def consume_extension_connect_code(
        self,
        *,
        code_hash: str,
        platform_slug: PlatformSlug,
        now: datetime | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        check_time = now or datetime.now(UTC)
        with self._runtime_lock:
            rec = self.extension_connect_codes.get(code_hash)
            if rec is None:
                return "not_found", None
            if rec["consumed_at"] is not None:
                return "already_used", None
            exp = rec["expires_at"]
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp <= check_time:
                return "expired", None
            if rec["platform_slug"] != platform_slug.value:
                return "wrong_platform", None
            rec["consumed_at"] = check_time
            return "ok", dict(rec)


class SupabaseRepository(TerminatorRepository):
    """Production repository backed by Supabase PostgreSQL via service_role client."""

    def __init__(self, client: Client) -> None:
        self._client = client

    def list_platforms(self) -> list[SocialPlatformRead]:
        resp = self._client.table("social_platforms").select("*").order("priority_order").execute()
        return [SocialPlatformRead(**row) for row in (resp.data or [])]

    def get_platform_by_slug(self, slug: PlatformSlug) -> SocialPlatformRead | None:
        resp = (
            self._client.table("social_platforms").select("*").eq("slug", slug.value).limit(1).execute()
        )
        return SocialPlatformRead(**resp.data[0]) if resp.data else None

    def list_identity_profiles(self, user_id: UUID) -> list[IdentityProfileRead]:
        resp = (
            self._client.table("identity_profiles")
            .select("*")
            .eq("user_id", str(user_id))
            .execute()
        )
        return [IdentityProfileRead(**row) for row in (resp.data or [])]

    def create_identity_profile(
        self, user_id: UUID, payload: IdentityProfileCreate
    ) -> IdentityProfileRead:
        data = {
            "user_id": str(user_id),
            "profile_label": payload.profile_label,
            "full_name": payload.full_name,
            "known_usernames": payload.known_usernames,
            "known_profile_urls": payload.known_profile_urls,
            "email_hashes": [hash_identifier(e) for e in payload.emails],
            "location_hints": payload.location_hints,
            "bio_keywords": payload.bio_keywords,
            "is_primary": payload.is_primary,
        }
        resp = self._client.table("identity_profiles").insert(data).execute()
        return IdentityProfileRead(**resp.data[0])

    def delete_identity_profile(self, user_id: UUID, profile_id: UUID) -> bool:
        resp = (
            self._client.table("identity_profiles")
            .delete()
            .eq("id", str(profile_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return len(resp.data or []) > 0

    def upsert_session_vault(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        encrypted_session_state: str,
        session_expires_at: datetime | None = None,
        profile_path: str | None = None,
        last_verified_at: datetime | None = None,
        expiry_source: str | None = None,
    ) -> VaultAccountStatusRead:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            raise ValueError(f"Unknown platform {platform_slug}")
        verified_ts = last_verified_at or datetime.now(UTC)
        row = {
            "user_id": str(user_id),
            "platform_id": str(platform.id),
            "encrypted_session_state": encrypted_session_state,
            "session_expires_at": (
                session_expires_at.isoformat() if session_expires_at else None
            ),
            "last_verified_at": verified_ts.isoformat(),
            "status": "active",
        }
        resp = (
            self._client.table("credential_vault")
            .upsert(row, on_conflict="user_id,platform_id")
            .execute()
        )
        d = resp.data[0]
        return VaultAccountStatusRead(
            id=d["id"],
            user_id=d["user_id"],
            platform_id=d["platform_id"],
            platform_slug=platform_slug,
            status=d["status"],
            daily_actions_count=d.get("daily_actions_count", 0),
            profile_path=profile_path,
            session_expires_at=d.get("session_expires_at"),
            expiry_source=expiry_source,
            last_verified_at=d.get("last_verified_at"),
            created_at=d["created_at"],
        )

    def get_session_ciphertext(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> tuple[UUID, str, datetime | None] | None:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            return None
        resp = (
            self._client.table("credential_vault")
            .select("id, encrypted_session_state, session_expires_at, status")
            .eq("user_id", str(user_id))
            .eq("platform_id", str(platform.id))
            .limit(1)
            .execute()
        )
        if not resp.data or resp.data[0]["status"] == "disabled":
            return None
        row = resp.data[0]
        exp_raw = row.get("session_expires_at")
        exp_dt = datetime.fromisoformat(exp_raw) if exp_raw else None
        return UUID(row["id"]), row["encrypted_session_state"], exp_dt

    def get_vault_status(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> VaultAccountStatusRead | None:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            return None
        resp = (
            self._client.table("credential_vault")
            .select(
                "id, user_id, platform_id, status, daily_actions_count, "
                "session_expires_at, last_verified_at, created_at"
            )
            .eq("user_id", str(user_id))
            .eq("platform_id", str(platform.id))
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        row = dict(resp.data[0])
        row["platform_slug"] = platform_slug
        return VaultAccountStatusRead(**row)

    def list_vault_statuses(self, user_id: UUID) -> list[VaultAccountStatusRead]:
        slug_by_id = {str(p.id): p.slug for p in self.list_platforms()}
        resp = (
            self._client.table("credential_vault")
            .select(
                "id, user_id, platform_id, status, daily_actions_count, "
                "session_expires_at, last_verified_at, created_at, social_platforms(slug)"
            )
            .eq("user_id", str(user_id))
            .execute()
        )
        out: list[VaultAccountStatusRead] = []
        for row in resp.data or []:
            plat = row.pop("social_platforms", None) or {}
            slug = plat.get("slug") if isinstance(plat, dict) else None
            if not slug:
                slug = slug_by_id.get(str(row.get("platform_id", "")))
            if slug is None:
                continue
            row["platform_slug"] = slug
            out.append(VaultAccountStatusRead(**row))
        return out

    def list_active_persistent_profile_keys(self) -> set[tuple[str, str]]:
        now = datetime.now(UTC)
        slug_by_id = {str(p.id): p.slug.value for p in self.list_platforms()}
        resp = (
            self._client.table("credential_vault")
            .select("user_id, platform_id, status, session_expires_at")
            .eq("status", "active")
            .execute()
        )
        active: set[tuple[str, str]] = set()
        for row in resp.data or []:
            slug = slug_by_id.get(str(row.get("platform_id", "")))
            if not slug:
                continue
            raw_exp = row.get("session_expires_at")
            if raw_exp:
                exp_dt = datetime.fromisoformat(str(raw_exp))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=UTC)
                if exp_dt <= now:
                    continue
            active.add((str(row["user_id"]), slug))
        return active

    def delete_vault_login(self, user_id: UUID, platform_slug: PlatformSlug) -> bool:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            return False
        resp = (
            self._client.table("credential_vault")
            .delete()
            .eq("user_id", str(user_id))
            .eq("platform_id", str(platform.id))
            .execute()
        )
        self._client.table("browser_sessions").delete().eq("user_id", str(user_id)).eq(
            "platform_id", str(platform.id)
        ).execute()
        return len(resp.data or []) > 0

    def increment_vault_daily_actions(
        self, user_id: UUID, platform_slug: PlatformSlug, daily_cap: int
    ) -> int:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            return 0
        resp = (
            self._client.table("credential_vault")
            .select("id, daily_actions_count, daily_actions_reset_at")
            .eq("user_id", str(user_id))
            .eq("platform_id", str(platform.id))
            .limit(1)
            .execute()
        )
        if not resp.data:
            return 0
        row = resp.data[0]
        count = int(row.get("daily_actions_count", 0))
        reset_at = datetime.fromisoformat(row["daily_actions_reset_at"])
        now = datetime.now(UTC)
        if reset_at <= now:
            count = 0
            reset_at = now + timedelta(days=1)
        if count >= daily_cap:
            raise PermissionError(f"Daily action cap ({daily_cap}) reached for {platform_slug.value}.")
        count += 1
        self._client.table("credential_vault").update(
            {"daily_actions_count": count, "daily_actions_reset_at": reset_at.isoformat()}
        ).eq("id", row["id"]).execute()
        return count

    def update_vault_status(
        self, user_id: UUID, platform_slug: PlatformSlug, status: str
    ) -> None:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            return
        updates: dict[str, Any] = {"status": status}
        if status == "active":
            updates["last_verified_at"] = datetime.now(UTC).isoformat()
        self._client.table("credential_vault").update(updates).eq(
            "user_id", str(user_id)
        ).eq("platform_id", str(platform.id)).execute()

    def upsert_browser_session(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        profile_dir_name: str,
        session_status: str,
        expires_at: datetime,
        challenge_reason: str | None = None,
        challenge_url: str | None = None,
        detected_at: datetime | None = None,
        block_type: str | None = None,
        cooldown_until: datetime | None = None,
        consecutive_blocks: int | None = None,
        actions_executed_count: int | None = None,
        last_authenticated_at: datetime | None = None,
    ) -> BrowserSessionRead:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            raise ValueError(f"Unknown platform {platform_slug}")
        row: dict[str, Any] = {
            "user_id": str(user_id),
            "platform_id": str(platform.id),
            "profile_dir_name": profile_dir_name,
            "session_status": session_status,
            "challenge_reason": challenge_reason,
            "challenge_url": challenge_url,
            "expires_at": expires_at.isoformat(),
        }
        if detected_at is not None or session_status != "blocked":
            row["detected_at"] = detected_at.isoformat() if detected_at else None
        if block_type is not None or session_status != "blocked":
            row["block_type"] = block_type
        if cooldown_until is not None or session_status != "blocked":
            row["cooldown_until"] = cooldown_until.isoformat() if cooldown_until else None
        if consecutive_blocks is not None:
            row["consecutive_blocks"] = consecutive_blocks
        if actions_executed_count is not None:
            row["actions_executed_count"] = actions_executed_count
        if last_authenticated_at is not None:
            row["last_authenticated_at"] = last_authenticated_at.isoformat()
        resp = (
            self._client.table("browser_sessions")
            .upsert(row, on_conflict="user_id,platform_id")
            .execute()
        )
        d = resp.data[0]
        d["platform_slug"] = platform_slug.value
        return BrowserSessionRead(**d)

    def get_browser_session(
        self, user_id: UUID, platform_slug: PlatformSlug
    ) -> BrowserSessionRead | None:
        platform = self.get_platform_by_slug(platform_slug)
        if platform is None:
            return None
        resp = (
            self._client.table("browser_sessions")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("platform_id", str(platform.id))
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        d = resp.data[0]
        d["platform_slug"] = platform_slug.value
        return BrowserSessionRead(**d)

    def list_browser_sessions(self, user_id: UUID) -> list[BrowserSessionRead]:
        resp = (
            self._client.table("browser_sessions")
            .select("*, social_platforms(slug)")
            .eq("user_id", str(user_id))
            .execute()
        )
        out: list[BrowserSessionRead] = []
        for row in resp.data or []:
            plat = row.pop("social_platforms", None) or {}
            row["platform_slug"] = plat.get("slug")
            out.append(BrowserSessionRead(**row))
        return out

    def list_campaigns(self, user_id: UUID) -> list[CampaignRead]:
        resp = (
            self._client.table("erasure_campaigns")
            .select("*")
            .eq("user_id", str(user_id))
            .order("created_at", desc=True)
            .execute()
        )
        return [CampaignRead(**row) for row in (resp.data or [])]

    def get_campaign(self, user_id: UUID, campaign_id: UUID) -> CampaignRead | None:
        resp = (
            self._client.table("erasure_campaigns")
            .select("*")
            .eq("id", str(campaign_id))
            .eq("user_id", str(user_id))
            .limit(1)
            .execute()
        )
        return CampaignRead(**resp.data[0]) if resp.data else None

    def create_campaign(
        self, user_id: UUID, payload: CampaignCreate, framework: AgentFramework
    ) -> CampaignRead:
        data: dict[str, Any] = {
            "user_id": str(user_id),
            "title": payload.title,
            "target_platforms": [p.value for p in payload.target_platforms],
            "status": LifecycleStatus.DISCOVERED.value,
            "active_framework": framework.value,
            "is_simulation": payload.is_simulation,
            "started_at": datetime.now(UTC).isoformat(),
        }
        if "live_platforms" in payload.model_fields_set:
            data["summary_stats"] = {
                "live_platforms": [p.value for p in payload.live_platforms]
            }
        resp = self._client.table("erasure_campaigns").insert(data).execute()
        return CampaignRead(**resp.data[0])

    def update_campaign_mode(
        self,
        user_id: UUID,
        campaign_id: UUID,
        *,
        is_simulation: bool,
        live_platforms: list[PlatformSlug],
    ) -> CampaignRead | None:
        campaign = self.get_campaign(user_id, campaign_id)
        if campaign is None:
            return None
        stats = dict(campaign.summary_stats or {})
        stats["live_platforms"] = [p.value for p in live_platforms] if not is_simulation else []
        resp = (
            self._client.table("erasure_campaigns")
            .update({"is_simulation": is_simulation, "summary_stats": stats})
            .eq("id", str(campaign_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return CampaignRead(**resp.data[0]) if resp.data else None

    def update_campaign_platforms(
        self,
        user_id: UUID,
        campaign_id: UUID,
        target_platforms: list[PlatformSlug],
    ) -> CampaignRead | None:
        if not target_platforms:
            return None
        resp = (
            self._client.table("erasure_campaigns")
            .update({"target_platforms": [p.value for p in target_platforms]})
            .eq("id", str(campaign_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return CampaignRead(**resp.data[0]) if resp.data else None

    def update_campaign_summary_stats(
        self,
        user_id: UUID,
        campaign_id: UUID,
        updates: dict[str, Any],
    ) -> CampaignRead | None:
        campaign = self.get_campaign(user_id, campaign_id)
        if campaign is None:
            return None
        stats = dict(campaign.summary_stats or {})
        for k, v in updates.items():
            if v is None:
                stats.pop(k, None)
            else:
                stats[k] = v
        resp = (
            self._client.table("erasure_campaigns")
            .update({"summary_stats": stats})
            .eq("id", str(campaign_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return CampaignRead(**resp.data[0]) if resp.data else None

    def update_campaign_status(
        self,
        user_id: UUID,
        campaign_id: UUID,
        status: LifecycleStatus,
        summary_stats: dict[str, Any] | None = None,
    ) -> CampaignRead | None:
        updates: dict[str, Any] = {"status": status.value}
        if summary_stats is not None:
            existing_campaign = self.get_campaign(user_id, campaign_id)
            merged = dict((existing_campaign.summary_stats if existing_campaign else None) or {})
            merged.update(summary_stats)
            updates["summary_stats"] = merged
        if status == LifecycleStatus.VERIFIED:
            updates["completed_at"] = datetime.now(UTC).isoformat()
        resp = (
            self._client.table("erasure_campaigns")
            .update(updates)
            .eq("id", str(campaign_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return CampaignRead(**resp.data[0]) if resp.data else None

    def list_footprints(
        self, user_id: UUID, campaign_id: UUID | None = None
    ) -> list[FootprintRead]:
        query = self._client.table("footprints").select("*").eq("user_id", str(user_id))
        if campaign_id is not None:
            query = query.eq("campaign_id", str(campaign_id))
        resp = query.execute()
        return [FootprintRead(**row) for row in (resp.data or [])]

    def create_or_update_footprint(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        platform_id: UUID,
        vault_id: UUID | None,
        external_item_id: str | None,
        content_type: ContentType,
        source_url: str,
        content_hash: str | None,
        redacted_preview: str | None,
        pii_categories: list[str],
        match_classification: MatchClassification,
        confidence_score: float,
        removal_strategy: RemovalStrategy,
        planned_actions: list[dict[str, Any]] | None = None,
        status: LifecycleStatus = LifecycleStatus.DISCOVERED,
        duplicate_of_id: UUID | None = None,
    ) -> FootprintRead:
        row = {
            "user_id": str(user_id),
            "campaign_id": str(campaign_id),
            "platform_id": str(platform_id),
            "vault_id": str(vault_id) if vault_id else None,
            "duplicate_of_id": str(duplicate_of_id) if duplicate_of_id else None,
            "external_item_id": external_item_id,
            "content_type": content_type.value,
            "source_url": source_url,
            "content_hash": content_hash,
            "redacted_preview": redacted_preview,
            "pii_categories": pii_categories,
            "match_classification": match_classification.value,
            "confidence_score": confidence_score,
            "removal_strategy": removal_strategy.value,
            "planned_actions": planned_actions or [],
            "status": status.value,
        }
        if external_item_id:
            existing_resp = (
                self._client.table("footprints")
                .select("id, vault_id")
                .eq("campaign_id", str(campaign_id))
                .eq("platform_id", str(platform_id))
                .eq("external_item_id", external_item_id)
                .limit(1)
                .execute()
            )
            if existing_resp.data:
                existing_row = existing_resp.data[0]
                if not row["vault_id"] and existing_row.get("vault_id"):
                    row["vault_id"] = existing_row["vault_id"]
                resp = (
                    self._client.table("footprints")
                    .update(row)
                    .eq("id", existing_row["id"])
                    .eq("user_id", str(user_id))
                    .execute()
                )
                return FootprintRead(**resp.data[0])
        resp = self._client.table("footprints").insert(row).execute()
        return FootprintRead(**resp.data[0])

    def get_footprint(self, user_id: UUID, footprint_id: UUID) -> FootprintRead | None:
        resp = (
            self._client.table("footprints")
            .select("*")
            .eq("id", str(footprint_id))
            .eq("user_id", str(user_id))
            .limit(1)
            .execute()
        )
        return FootprintRead(**resp.data[0]) if resp.data else None

    def update_footprint_fields(
        self, user_id: UUID, footprint_id: UUID, updates: dict[str, Any]
    ) -> FootprintRead | None:
        serialized: dict[str, Any] = {}
        for k, v in updates.items():
            if isinstance(v, UUID):
                serialized[k] = str(v)
            elif hasattr(v, "value"):
                serialized[k] = v.value
            else:
                serialized[k] = v
        resp = (
            self._client.table("footprints")
            .update(serialized)
            .eq("id", str(footprint_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return FootprintRead(**resp.data[0]) if resp.data else None

    def add_footprint_evidence(
        self,
        *,
        user_id: UUID,
        footprint_id: UUID,
        evidence_type: str,
        evidence_payload: dict[str, Any],
        sha256_digest: str,
        storage_path: str | None = None,
    ) -> None:
        self._client.table("footprint_evidence").insert(
            {
                "user_id": str(user_id),
                "footprint_id": str(footprint_id),
                "evidence_type": evidence_type,
                "storage_path": storage_path,
                "evidence_payload": evidence_payload,
                "sha256_digest": sha256_digest,
            }
        ).execute()

    def list_footprint_evidence(
        self,
        user_id: UUID,
        footprint_id: UUID,
        *,
        evidence_type: str | None = None,
    ) -> list[dict[str, Any]]:
        q = (
            self._client.table("footprint_evidence")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("footprint_id", str(footprint_id))
        )
        if evidence_type is not None:
            q = q.eq("evidence_type", evidence_type)
        resp = q.order("collected_at").execute()
        return list(resp.data or [])

    def grant_consent(
        self,
        user_id: UUID,
        payload: ConsentGrantRequest,
        platform_slug: PlatformSlug | None = None,
        account_label: str | None = None,
    ) -> ConsentRead:
        now = datetime.now(UTC)
        phrase_verified = False
        if payload.action_type == "account_deletion" and platform_slug and account_label:
            expected = build_account_deletion_phrase(platform_slug.value, account_label)
            phrase_verified = (payload.confirmation_phrase or "").strip() == expected

        data = {
            "user_id": str(user_id),
            "campaign_id": str(payload.campaign_id) if payload.campaign_id else None,
            "vault_id": str(payload.vault_id) if payload.vault_id else None,
            "action_type": payload.action_type.value,
            "target_scope": {"footprint_ids": [str(fid) for fid in payload.footprint_ids]},
            "consent_text_version": payload.consent_text_version,
            "confirmation_phrase_verified": phrase_verified,
            "granted_at": now.isoformat(),
            "expires_at": (now + timedelta(hours=payload.expires_in_hours)).isoformat(),
        }
        resp = self._client.table("consents").insert(data).execute()
        return ConsentRead(**resp.data[0])

    def list_consents(self, user_id: UUID, campaign_id: UUID | None = None) -> list[ConsentRead]:
        query = self._client.table("consents").select("*").eq("user_id", str(user_id))
        if campaign_id is not None:
            query = query.eq("campaign_id", str(campaign_id))
        resp = query.execute()
        return [ConsentRead(**row) for row in (resp.data or [])]

    def get_consent(self, user_id: UUID, consent_id: UUID) -> ConsentRead | None:
        resp = (
            self._client.table("consents")
            .select("*")
            .eq("id", str(consent_id))
            .eq("user_id", str(user_id))
            .limit(1)
            .execute()
        )
        return ConsentRead(**resp.data[0]) if resp.data else None

    def revoke_vault_consents(self, user_id: UUID, vault_id: UUID) -> None:
        self._client.table("consents").update(
            {"revoked_at": datetime.now(UTC).isoformat()}
        ).eq("user_id", str(user_id)).eq("vault_id", str(vault_id)).is_("revoked_at", "null").execute()

    def get_deletion_request_by_idempotency(
        self, user_id: UUID, idempotency_key: str
    ) -> DeletionRequestRead | None:
        resp = (
            self._client.table("deletion_requests")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("idempotency_key", idempotency_key)
            .limit(1)
            .execute()
        )
        return DeletionRequestRead(**resp.data[0]) if resp.data else None

    def create_deletion_request(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID | None,
        consent_id: UUID,
        vault_id: UUID | None,
        execution_mode: ExecutionMode,
        operation_type: OperationType,
        idempotency_key: str,
        status: LifecycleStatus,
        external_request_id: str | None = None,
    ) -> DeletionRequestRead:
        resp = self._client.table("deletion_requests").insert(
            {
                "user_id": str(user_id),
                "campaign_id": str(campaign_id),
                "footprint_id": str(footprint_id) if footprint_id else None,
                "consent_id": str(consent_id),
                "vault_id": str(vault_id) if vault_id else None,
                "execution_mode": execution_mode.value,
                "operation_type": operation_type.value,
                "idempotency_key": idempotency_key,
                "external_request_id": external_request_id,
                "status": status.value,
                "submitted_at": (
                    datetime.now(UTC).isoformat() if status == LifecycleStatus.SUBMITTED else None
                ),
            }
        ).execute()
        return DeletionRequestRead(**resp.data[0])

    def update_deletion_request(
        self, user_id: UUID, request_id: UUID, updates: dict[str, Any]
    ) -> DeletionRequestRead | None:
        resp = (
            self._client.table("deletion_requests")
            .update(updates)
            .eq("id", str(request_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return DeletionRequestRead(**resp.data[0]) if resp.data else None

    def list_deletion_requests(
        self, user_id: UUID, campaign_id: UUID
    ) -> list[DeletionRequestRead]:
        resp = (
            self._client.table("deletion_requests")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("campaign_id", str(campaign_id))
            .execute()
        )
        return [DeletionRequestRead(**row) for row in (resp.data or [])]

    def add_request_event(
        self,
        *,
        user_id: UUID,
        deletion_request_id: UUID,
        from_status: str | None,
        to_status: str,
        actor_type: str,
        event_payload: dict[str, Any] | None = None,
    ) -> None:
        self._client.table("request_events").insert(
            {
                "user_id": str(user_id),
                "deletion_request_id": str(deletion_request_id),
                "from_status": from_status,
                "to_status": to_status,
                "actor_type": actor_type,
                "event_payload": event_payload or {},
            }
        ).execute()

    def add_verification_result(
        self,
        *,
        user_id: UUID,
        footprint_id: UUID,
        deletion_request_id: UUID | None,
        outcome: VerificationOutcome,
        check_method: str,
        http_status: int | None,
        api_confirmed_absent: bool | None,
        notes: str,
        next_check_at: datetime | None = None,
    ) -> VerificationResultRead:
        resp = self._client.rpc(
            "upsert_verification_result",
            {
                "p_user_id": str(user_id),
                "p_footprint_id": str(footprint_id),
                "p_deletion_request_id": (
                    str(deletion_request_id) if deletion_request_id else None
                ),
                "p_outcome": outcome.value,
                "p_check_method": check_method,
                "p_http_status": http_status,
                "p_api_confirmed_absent": api_confirmed_absent,
                "p_notes": notes,
                "p_next_check_at": next_check_at.isoformat() if next_check_at else None,
            },
        ).execute()
        data = resp.data[0] if isinstance(resp.data, list) else resp.data
        return VerificationResultRead(**data)

    def list_verification_results(
        self, user_id: UUID, footprint_id: UUID
    ) -> list[VerificationResultRead]:
        resp = (
            self._client.table("verification_results")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("footprint_id", str(footprint_id))
            .order("checked_at", desc=True)
            .execute()
        )
        return [VerificationResultRead(**row) for row in (resp.data or [])]

    def record_agent_task(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        framework: AgentFramework,
        agent_name: str,
        model_name: str,
        status: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        tool_calls_summary: list[dict[str, Any]] | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        resp = self._client.table("agent_tasks").insert(
            {
                "user_id": str(user_id),
                "campaign_id": str(campaign_id),
                "framework": framework.value,
                "agent_name": agent_name,
                "model_name": model_name,
                "status": status,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "latency_ms": latency_ms,
                "tool_calls_summary": tool_calls_summary or [],
                "error_message": error_message,
                "completed_at": now if status in ("completed", "failed") else None,
            }
        ).execute()
        return resp.data[0]

    def list_agent_tasks(self, user_id: UUID, campaign_id: UUID) -> list[dict[str, Any]]:
        resp = (
            self._client.table("agent_tasks")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("campaign_id", str(campaign_id))
            .order("started_at", desc=False)
            .execute()
        )
        return resp.data or []

    def record_audit_log(
        self,
        *,
        user_id: UUID | None,
        actor_type: str,
        action: str,
        resource_type: str,
        decision: str,
        reason: str = "",
        resource_id: UUID | None = None,
        framework: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._client.table("audit_logs").insert(
            {
                "user_id": str(user_id) if user_id else None,
                "actor_type": actor_type,
                "framework": framework,
                "action": action,
                "resource_type": resource_type,
                "resource_id": str(resource_id) if resource_id else None,
                "decision": decision,
                "reason": reason,
                "metadata": metadata or {},
            }
        ).execute()

    def list_audit_logs(self, user_id: UUID, limit: int = 50) -> list[dict[str, Any]]:
        resp = (
            self._client.table("audit_logs")
            .select("*")
            .eq("user_id", str(user_id))
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return resp.data or []

    def create_campaign_message(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        role: MessageRole,
        message_type: MessageType,
        payload: dict[str, Any],
    ) -> CampaignMessageRead:
        resp = self._client.table("campaign_messages").insert(
            {
                "user_id": str(user_id),
                "campaign_id": str(campaign_id),
                "role": role.value,
                "message_type": message_type.value,
                "payload": payload,
            }
        ).execute()
        return CampaignMessageRead(**resp.data[0])

    def list_campaign_messages(
        self, user_id: UUID, campaign_id: UUID
    ) -> list[CampaignMessageRead]:
        resp = (
            self._client.table("campaign_messages")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("campaign_id", str(campaign_id))
            .order("created_at", desc=False)
            .execute()
        )
        return [CampaignMessageRead(**row) for row in (resp.data or [])]

    def create_approval_token(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        raw_token: str,
        footprint_ids: list[UUID],
        expires_at: datetime,
        action_type: str = "content_removal",
    ) -> UUID:
        resp = (
            self._client.table("approval_tokens")
            .insert(
                {
                    "user_id": str(user_id),
                    "campaign_id": str(campaign_id),
                    "confirm_token_hash": sha256_text(raw_token),
                    "footprint_ids": [str(fid) for fid in footprint_ids],
                    "action_type": action_type,
                    "expires_at": expires_at.isoformat(),
                }
            )
            .execute()
        )
        return UUID(str(resp.data[0]["id"]))

    def get_approval_token(
        self,
        user_id: UUID,
        approval_card_id: UUID,
    ) -> dict[str, Any] | None:
        resp = (
            self._client.table("approval_tokens")
            .select("*")
            .eq("id", str(approval_card_id))
            .eq("user_id", str(user_id))
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        row = dict(resp.data[0])
        row["footprint_ids"] = {str(fid) for fid in (row.get("footprint_ids") or [])}
        return row

    def consume_approval_and_grant_consent(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        action_type: ConsentActionType,
        requested_footprint_ids: list[UUID],
        approval_card_id: UUID | None = None,
        raw_token: str | None = None,
        consent_text_version: str = "2026-12-v1",
        expires_in_hours: int = 24,
    ) -> ConsentRead | None:
        if not requested_footprint_ids or (approval_card_id is None and raw_token is None):
            return None
        expires_at = datetime.now(UTC) + timedelta(hours=expires_in_hours)
        resp = self._client.rpc(
            "consume_approval_and_grant_consent",
            {
                "p_user_id": str(user_id),
                "p_campaign_id": str(campaign_id),
                "p_action_type": action_type.value,
                "p_footprint_ids": [str(fid) for fid in requested_footprint_ids],
                "p_approval_card_id": str(approval_card_id) if approval_card_id else None,
                "p_confirm_token_hash": sha256_text(raw_token) if raw_token else None,
                "p_consent_text_version": consent_text_version,
                "p_expires_at": expires_at.isoformat(),
            },
        ).execute()
        data = resp.data
        if isinstance(data, list):
            data = data[0] if data else None
        if not data or not isinstance(data, dict) or not data.get("id"):
            return None
        return ConsentRead(**data)

    def consume_approval_token(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        raw_token: str,
        requested_footprint_ids: list[UUID],
        action_type: str = "content_removal",
    ) -> UUID | None:
        req_set = {str(fid) for fid in requested_footprint_ids}
        if not req_set:
            return None
        token_hash = sha256_text(raw_token)
        now = datetime.now(UTC)
        resp = (
            self._client.table("approval_tokens")
            .update({"consumed_at": now.isoformat(), "used_at": now.isoformat()})
            .eq("confirm_token_hash", token_hash)
            .eq("user_id", str(user_id))
            .eq("campaign_id", str(campaign_id))
            .eq("action_type", action_type)
            .is_("consumed_at", "null")
            .is_("used_at", "null")
            .gt("expires_at", now.isoformat())
            .execute()
        )
        if not resp.data:
            return None
        rec = resp.data[0]
        allowed = {str(fid) for fid in (rec.get("footprint_ids") or [])}
        if allowed != req_set:
            self._client.table("approval_tokens").update(
                {"consumed_at": None, "used_at": None}
            ).eq("id", rec["id"]).execute()
            return None
        return UUID(str(rec["id"]))

    def upsert_live_session(
        self,
        *,
        user_id: UUID,
        platform_slug: PlatformSlug,
        instance_id: str,
        profile_dir: str,
        status: str,
        heartbeat_at: datetime | None = None,
    ) -> None:
        hb = (heartbeat_at or datetime.now(UTC)).isoformat()
        payload: dict[str, Any] = {
            "user_id": str(user_id),
            "platform_slug": platform_slug.value,
            "instance_id": instance_id,
            "profile_dir": profile_dir,
            "status": status,
            "heartbeat_at": hb,
            "disconnected_at": None if status == "live" else hb,
        }
        self._client.table("live_sessions").upsert(
            payload, on_conflict="user_id,platform_slug"
        ).execute()

    def list_live_sessions(self) -> list[dict[str, Any]]:
        resp = self._client.table("live_sessions").select("*").execute()
        out: list[dict[str, Any]] = []
        for row in resp.data or []:
            item = dict(row)
            item["user_id"] = UUID(str(row["user_id"]))
            item["platform_slug"] = PlatformSlug(row["platform_slug"])
            item["heartbeat_at"] = datetime.fromisoformat(str(row["heartbeat_at"]))
            out.append(item)
        return out

    def reconcile_stale_live_sessions(
        self, *, stale_after_seconds: int = 90, now: datetime | None = None
    ) -> int:
        check_time = now or datetime.now(UTC)
        cutoff = (check_time - timedelta(seconds=stale_after_seconds)).isoformat()
        resp = (
            self._client.table("live_sessions")
            .update({"status": "disconnected", "disconnected_at": check_time.isoformat()})
            .eq("status", "live")
            .lt("heartbeat_at", cutoff)
            .execute()
        )
        return len(resp.data or [])

    def record_rate_limit_call(
        self, user_id: str, platform_slug: str, called_at: datetime
    ) -> None:
        self._client.table("rate_limit_calls").insert(
            {
                "user_id": user_id,
                "platform_slug": platform_slug,
                "called_at": called_at.isoformat(),
            }
        ).execute()

    def count_rate_limit_calls(
        self, user_id: str, platform_slug: str, since: datetime
    ) -> int:
        resp = (
            self._client.table("rate_limit_calls")
            .select("id", count="exact")
            .eq("user_id", user_id)
            .eq("platform_slug", platform_slug)
            .gte("called_at", since.isoformat())
            .execute()
        )
        return int(resp.count if resp.count is not None else len(resp.data or []))

    def prune_rate_limit_calls(self, *, before: datetime) -> int:
        resp = (
            self._client.table("rate_limit_calls")
            .delete()
            .lt("called_at", before.isoformat())
            .execute()
        )
        return len(resp.data or [])

    def get_rate_limit_cooldown(
        self, user_id: str, platform_slug: str
    ) -> datetime | None:
        resp = (
            self._client.table("rate_limit_cooldowns")
            .select("cooldown_until")
            .eq("user_id", user_id)
            .eq("platform_slug", platform_slug)
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        return datetime.fromisoformat(str(resp.data[0]["cooldown_until"]))

    def set_rate_limit_cooldown(
        self, user_id: str, platform_slug: str, cooldown_until: datetime
    ) -> datetime:
        resp = self._client.rpc(
            "set_rate_limit_cooldown",
            {
                "p_user_id": user_id,
                "p_platform_slug": platform_slug,
                "p_cooldown_until": cooldown_until.isoformat(),
            },
        ).execute()
        val = resp.data
        if isinstance(val, list):
            val = val[0] if val else cooldown_until.isoformat()
        return datetime.fromisoformat(str(val))

    def upsert_flow_state(
        self,
        *,
        flow_id: UUID,
        user_id: UUID,
        platform_slug: PlatformSlug,
        login_url: str,
        profile_dir: str,
        consent_text_version: str,
        campaign_id: UUID | None,
        status: str,
        detail: str,
        expires_at: datetime,
        account_label: str | None = None,
        session_expires_at: datetime | None = None,
        expiry_source: str | None = None,
        vault_status_json: dict[str, Any] | None = None,
        updated_at: datetime | None = None,
    ) -> None:
        self._client.table("flow_state").upsert(
            {
                "flow_id": str(flow_id),
                "user_id": str(user_id),
                "platform_slug": platform_slug.value,
                "login_url": login_url,
                "profile_dir": profile_dir,
                "consent_text_version": consent_text_version,
                "campaign_id": str(campaign_id) if campaign_id else None,
                "status": status,
                "detail": detail,
                "account_label": account_label,
                "session_expires_at": session_expires_at.isoformat() if session_expires_at else None,
                "expiry_source": expiry_source,
                "vault_status_json": vault_status_json,
                "expires_at": expires_at.isoformat(),
                "updated_at": (updated_at or datetime.now(UTC)).isoformat(),
            },
            on_conflict="flow_id",
        ).execute()

    def get_flow_state(self, user_id: UUID, flow_id: UUID) -> dict[str, Any] | None:
        resp = (
            self._client.table("flow_state")
            .select("*")
            .eq("flow_id", str(flow_id))
            .eq("user_id", str(user_id))
            .limit(1)
            .execute()
        )
        if not resp.data:
            return None
        row = dict(resp.data[0])
        row["flow_id"] = UUID(str(row["flow_id"]))
        row["user_id"] = UUID(str(row["user_id"]))
        row["platform_slug"] = PlatformSlug(row["platform_slug"])
        row["expires_at"] = datetime.fromisoformat(str(row["expires_at"]))
        row["updated_at"] = datetime.fromisoformat(str(row["updated_at"]))
        if row.get("session_expires_at"):
            row["session_expires_at"] = datetime.fromisoformat(str(row["session_expires_at"]))
        return row

    def reap_flow_states(
        self, *, now: datetime, terminal_retention: timedelta
    ) -> int:
        cutoff = (now - terminal_retention).isoformat()
        exp_resp = (
            self._client.table("flow_state")
            .update(
                {
                    "status": "expired",
                    "detail": "Flow expired before login completed.",
                    "updated_at": now.isoformat(),
                }
            )
            .in_("status", ["awaiting_login", "challenge_detected"])
            .lte("expires_at", now.isoformat())
            .execute()
        )
        del_resp = (
            self._client.table("flow_state")
            .delete()
            .in_("status", ["completed", "failed", "expired"])
            .lte("updated_at", cutoff)
            .execute()
        )
        return len(exp_resp.data or []) + len(del_resp.data or [])

    def append_flow_event(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        event_type: str,
        payload: dict[str, Any],
        created_at: datetime | None = None,
    ) -> int:
        body: dict[str, Any] = {
            "user_id": str(user_id),
            "campaign_id": str(campaign_id),
            "event_type": event_type,
            "payload": payload,
        }
        if created_at is not None:
            body["created_at"] = created_at.isoformat()
        resp = self._client.table("flow_events").insert(body).execute()
        return int(resp.data[0]["id"])

    def list_flow_events_since(
        self,
        user_id: UUID,
        campaign_id: UUID,
        *,
        after_id: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 500))
        resp = (
            self._client.table("flow_events")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("campaign_id", str(campaign_id))
            .gt("id", after_id)
            .order("id")
            .limit(capped)
            .execute()
        )
        return list(resp.data or [])

    def prune_flow_events(self, *, before: datetime) -> int:
        resp = (
            self._client.table("flow_events")
            .delete()
            .lt("created_at", before.isoformat())
            .execute()
        )
        return len(resp.data or [])

    def create_execution_job(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        consent_id: UUID,
        footprint_ids: list[UUID],
    ) -> dict[str, Any]:
        resp = (
            self._client.table("execution_jobs")
            .insert(
                {
                    "user_id": str(user_id),
                    "campaign_id": str(campaign_id),
                    "consent_id": str(consent_id),
                    "status": "queued",
                    "total_items": len(footprint_ids),
                    "processed_items": 0,
                    "attempt_count": 0,
                    "footprint_ids": [str(fid) for fid in footprint_ids],
                }
            )
            .execute()
        )
        return dict(resp.data[0])

    def get_execution_job(self, user_id: UUID, job_id: UUID) -> dict[str, Any] | None:
        resp = (
            self._client.table("execution_jobs")
            .select("*")
            .eq("id", str(job_id))
            .eq("user_id", str(user_id))
            .limit(1)
            .execute()
        )
        return dict(resp.data[0]) if resp.data else None

    def update_execution_job(
        self, user_id: UUID, job_id: UUID, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        resp = (
            self._client.table("execution_jobs")
            .update({**updates, "updated_at": datetime.now(UTC).isoformat()})
            .eq("id", str(job_id))
            .eq("user_id", str(user_id))
            .execute()
        )
        return dict(resp.data[0]) if resp.data else None

    def reconcile_orphaned_execution_jobs(
        self, reason: str = "Server restarted before job completed."
    ) -> int:
        resp = (
            self._client.table("execution_jobs")
            .update(
                {
                    "status": "failed",
                    "last_error": reason,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            )
            .in_("status", ["queued", "running"])
            .execute()
        )
        return len(resp.data or [])

    def get_daily_action_count(
        self, user_id: UUID, platform_slug: PlatformSlug, action_date: str | None = None
    ) -> int:
        day = action_date or datetime.now(UTC).date().isoformat()
        resp = (
            self._client.table("daily_action_counters")
            .select("action_count")
            .eq("user_id", str(user_id))
            .eq("platform_slug", platform_slug.value)
            .eq("action_date", day)
            .limit(1)
            .execute()
        )
        if not resp.data:
            return 0
        return int(resp.data[0].get("action_count", 0))

    def increment_daily_action_count(
        self,
        user_id: UUID,
        platform_slug: PlatformSlug,
        daily_cap: int,
        action_date: str | None = None,
    ) -> int:
        day = action_date or datetime.now(UTC).date().isoformat()
        resp = self._client.rpc(
            "increment_daily_action_counter",
            {
                "p_user_id": str(user_id),
                "p_platform_slug": platform_slug.value,
                "p_action_date": day,
                "p_cap": daily_cap,
            },
        ).execute()
        return int(resp.data) if resp.data is not None else -1

    def create_extension_connect_code(
        self,
        *,
        code_hash: str,
        user_id: UUID,
        platform_slug: PlatformSlug,
        expires_at: datetime,
        consent_text_version: str = "2026-12-session-v1",
        campaign_id: UUID | None = None,
    ) -> dict[str, Any]:
        resp = (
            self._client.table("extension_connect_codes")
            .insert(
                {
                    "code_hash": code_hash,
                    "user_id": str(user_id),
                    "platform_slug": platform_slug.value,
                    "consent_text_version": consent_text_version,
                    "campaign_id": str(campaign_id) if campaign_id else None,
                    "expires_at": expires_at.isoformat(),
                }
            )
            .execute()
        )
        return dict(resp.data[0])

    def consume_extension_connect_code(
        self,
        *,
        code_hash: str,
        platform_slug: PlatformSlug,
        now: datetime | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        _ = now
        resp = self._client.rpc(
            "consume_extension_connect_code",
            {
                "p_code_hash": code_hash,
                "p_platform_slug": platform_slug.value,
            },
        ).execute()
        rows = resp.data or []
        if not rows:
            return "not_found", None
        row = rows[0]
        outcome = str(row.get("outcome", "not_found"))
        if outcome != "ok":
            return outcome, None
        return "ok", {
            "user_id": UUID(str(row["user_id"])),
            "campaign_id": UUID(str(row["campaign_id"])) if row.get("campaign_id") else None,
            "consent_text_version": str(row.get("consent_text_version") or "2026-12-session-v1"),
        }

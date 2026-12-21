"""Controlled Tool Gateway enforcing ownership, consent, sanitization, and audit logging."""

import logging
from typing import Any
from uuid import UUID

from agents.shared.orchestration.state_machine import assert_valid_transition
from backend.database.repositories import TerminatorRepository
from backend.integrations.base_connector import CapabilitySupport
from backend.integrations.social_media.base import DiscoveredItem, SocialConnector
from backend.integrations.social_media.browser.connector import (
    BrowserChallengeError,
    BrowserSessionConnector,
)
from backend.integrations.social_media.browser.session_manager import SessionBlockedError
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.integrations.social_media.simulator import SimulatedSocialConnector
from backend.schemas.domain import (
    CampaignRead,
    ConsentRead,
    ContentType,
    DeletionRequestRead,
    ExecutionMode,
    FootprintRead,
    LifecycleStatus,
    LoginOutcome,
    MatchClassification,
    OperationType,
    PlatformSlug,
    RemovalStrategy,
    VerificationOutcome,
    VerificationResultRead,
)
from backend.security.consent_guard import (
    ConsentViolationError,
    validate_content_removal_authorization,
)
from backend.security.encryption import sha256_text
from backend.security.rate_limiter import PlatformRateLimiter
from backend.security.sanitization import (
    create_redacted_preview,
    redact_secrets,
    wrap_untrusted_text,
)
from backend.security.vault import RunModeDecision, is_platform_connected, resolve_run_mode
from backend.services.classification_service import (
    assess_sensitivity_risk,
    classify_personal_information,
    detect_duplicate_footprints,
    match_user_identity,
)
from backend.services.rag_service import RAGPolicyService

logger = logging.getLogger(__name__)


class ToolAuthorizationError(PermissionError):
    """Raised when ownership or deterministic permission checks fail."""


class RunModeMismatchError(RuntimeError):
    """Raised when a pipeline stage would deviate from the campaign's stored run mode."""


class ToolGateway:
    """Single controlled gateway shared by both Google ADK and Azure AI Foundry agents."""

    def __init__(
        self,
        *,
        repo: TerminatorRepository,
        connectors: SocialConnectorRegistry,
        rate_limiter: PlatformRateLimiter | None = None,
        rag_service: RAGPolicyService | None = None,
        encryptor: Any | None = None,
    ) -> None:
        self._repo = repo
        self._connectors = connectors
        self._rate_limiter = rate_limiter or PlatformRateLimiter()
        self._rag = rag_service or RAGPolicyService()
        self._encryptor = encryptor
        self._sim_connectors: dict[tuple[UUID, PlatformSlug], SimulatedSocialConnector] = {}

    def mark_clean_run_completed(self, user_id: UUID, platform_slug: PlatformSlug) -> None:
        """Reset block ladder in browser_sessions after a clean post-cooldown run completes."""
        conn = self._connectors.get(platform_slug)
        sessions = getattr(conn, "_sessions", None)
        if sessions is not None and hasattr(sessions, "record_clean_run_if_needed"):
            sessions.record_clean_run_if_needed(user_id, platform_slug)

    def close_session(self, user_id: UUID, platform_slug: PlatformSlug) -> None:
        """Close the active browser session and encrypt idle persistent profile cookies."""
        conn = self._connectors.get(platform_slug)
        sessions = getattr(conn, "_sessions", None)
        if sessions is not None and hasattr(sessions, "close_session"):
            sessions.close_session(user_id, platform_slug)

    def get_stored_run_mode(
        self,
        *,
        campaign: CampaignRead,
        platform_slug: PlatformSlug,
    ) -> RunModeDecision | None:
        """Read the run mode locked onto the campaign record without re-calling resolve_run_mode."""
        stats = campaign.summary_stats if isinstance(campaign.summary_stats, dict) else {}
        stored_map = stats.get("resolved_run_modes")
        if not isinstance(stored_map, dict):
            return None
        entry = stored_map.get(platform_slug.value)
        if not isinstance(entry, dict) or entry.get("mode") not in ("live", "simulated"):
            return None
        return RunModeDecision(
            mode=entry["mode"],
            reason=str(entry.get("reason") or "stored_run_mode"),
            global_simulation_off=bool(entry.get("global_simulation_off", entry["mode"] == "live")),
            platform_opted_in=bool(entry.get("platform_opted_in", entry["mode"] == "live")),
            vault_connected=bool(entry.get("vault_connected", entry["mode"] == "live")),
            needs_setup=bool(entry.get("needs_setup", False)),
        )

    def store_run_mode(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        platform_slug: PlatformSlug,
        decision: RunModeDecision,
    ) -> CampaignRead:
        """Persist the resolved run mode onto the campaign record; forbid changing it mid-run."""
        campaign = self._require_campaign(user_id, campaign_id)
        existing = self.get_stored_run_mode(campaign=campaign, platform_slug=platform_slug)
        if existing is not None and existing.mode != decision.mode:
            raise RunModeMismatchError(
                f"Run mode mismatch on campaign {campaign_id} platform={platform_slug.value}: "
                f"stored mode is '{existing.mode}' and cannot change to '{decision.mode}' mid-run."
            )
        stats = dict(campaign.summary_stats or {})
        stored_map = dict(stats.get("resolved_run_modes") or {})
        stored_map[platform_slug.value] = {
            "mode": decision.mode,
            "reason": decision.reason,
            "global_simulation_off": decision.global_simulation_off,
            "platform_opted_in": decision.platform_opted_in,
            "vault_connected": decision.vault_connected,
            "needs_setup": decision.needs_setup,
        }
        any_live = any(
            isinstance(v, dict) and v.get("mode") == "live" for v in stored_map.values()
        )
        updated = self._repo.update_campaign_summary_stats(
            user_id,
            campaign_id,
            {
                "resolved_run_modes": stored_map,
                "run_mode": "live" if any_live else "simulated",
            },
        )
        assert updated is not None
        return updated

    def resolve_and_store_run_mode(
        self,
        *,
        user_id: UUID,
        campaign: CampaignRead,
        platform_slug: PlatformSlug,
    ) -> RunModeDecision:
        """Resolve run mode exactly once per (campaign, platform) and read the stored value thereafter."""
        existing = self.get_stored_run_mode(campaign=campaign, platform_slug=platform_slug)
        if existing is not None:
            return existing
        raw_conn = self._connectors.get(platform_slug)
        creds = getattr(raw_conn, "_creds", None)
        encryptor = (
            getattr(creds, "_encryptor", None) if creds is not None else None
        ) or self._encryptor
        stats = campaign.summary_stats if isinstance(campaign.summary_stats, dict) else {}
        live_platforms = stats.get("live_platforms", [])
        decision = resolve_run_mode(
            user_id,
            platform_slug,
            repo=self._repo,
            global_simulation=campaign.is_simulation,
            live_platforms=live_platforms,
            encryptor=encryptor,
        )
        logger.info(
            "run_mode_resolved campaign_id=%s platform=%s mode=%s reason=%s",
            campaign.id,
            platform_slug.value,
            decision.mode,
            decision.reason,
        )
        self.store_run_mode(
            user_id=user_id,
            campaign_id=campaign.id,
            platform_slug=platform_slug,
            decision=decision,
        )
        return decision

    def resolve_campaign_platform_mode(
        self,
        *,
        user_id: UUID,
        campaign: CampaignRead,
        platform_slug: PlatformSlug,
    ) -> RunModeDecision:
        """Return stored run mode for (campaign, platform), resolving and storing once if absent."""
        return self.resolve_and_store_run_mode(
            user_id=user_id,
            campaign=campaign,
            platform_slug=platform_slug,
        )

    def _assert_stage_matches_run_mode(
        self,
        *,
        campaign_id: UUID,
        platform_slug: PlatformSlug,
        stage: str,
        stored: RunModeDecision,
        connector: SocialConnector | None = None,
        strategy: RemovalStrategy | None = None,
        exec_mode: ExecutionMode | None = None,
        check_real_connector: bool = True,
    ) -> None:
        logger.info(
            "run_mode stage=%s campaign_id=%s platform=%s stored_mode=%s reason=%s",
            stage,
            campaign_id,
            platform_slug.value,
            stored.mode,
            stored.reason,
        )
        if stored.is_live:
            if connector is not None and isinstance(connector, SimulatedSocialConnector):
                raise RunModeMismatchError(
                    f"Run mode mismatch at stage={stage} campaign_id={campaign_id} "
                    f"platform={platform_slug.value}: stored mode is 'live' but connector is SimulatedSocialConnector."
                )
            if strategy == RemovalStrategy.SIMULATED:
                raise RunModeMismatchError(
                    f"Run mode mismatch at stage={stage} campaign_id={campaign_id} "
                    f"platform={platform_slug.value}: stored mode is 'live' but planned strategy is SIMULATED."
                )
            if exec_mode == ExecutionMode.SIMULATED:
                raise RunModeMismatchError(
                    f"Run mode mismatch at stage={stage} campaign_id={campaign_id} "
                    f"platform={platform_slug.value}: stored mode is 'live' but execution_mode is SIMULATED."
                )
        else:
            if (
                check_real_connector
                and connector is not None
                and isinstance(connector, BrowserSessionConnector)
            ):
                raise RunModeMismatchError(
                    f"Run mode mismatch at stage={stage} campaign_id={campaign_id} "
                    f"platform={platform_slug.value}: stored mode is 'simulated' but connector is BrowserSessionConnector."
                )
            if strategy == RemovalStrategy.BROWSER_SESSION:
                raise RunModeMismatchError(
                    f"Run mode mismatch at stage={stage} campaign_id={campaign_id} "
                    f"platform={platform_slug.value}: stored mode is 'simulated' but planned strategy is BROWSER_SESSION."
                )
            if exec_mode == ExecutionMode.BROWSER_SESSION:
                raise RunModeMismatchError(
                    f"Run mode mismatch at stage={stage} campaign_id={campaign_id} "
                    f"platform={platform_slug.value}: stored mode is 'simulated' but execution_mode is BROWSER_SESSION."
                )

    def _build_demo_simulator(
        self,
        *,
        user_id: UUID,
        campaign: CampaignRead,
        platform_slug: PlatformSlug,
        decision: RunModeDecision,
        connector: BrowserSessionConnector,
        usernames: list[str] | None = None,
        profile_urls: list[str] | None = None,
    ) -> SimulatedSocialConnector:
        if decision.is_live:
            raise RuntimeError(
                "Demo fixtures are unreachable when resolved run mode is live."
            )
        if decision.global_simulation_off and decision.platform_opted_in:
            raise BrowserChallengeError(
                LoginOutcome.FAILED,
                f"Live run refused to fall back to demo data ({decision.reason}).",
                None,
            )

        cache_key = (campaign.id, platform_slug)
        if cache_key in self._sim_connectors:
            return self._sim_connectors[cache_key]

        profiles = self._repo.list_identity_profiles(user_id)
        handle = (
            (usernames[0] if usernames else None)
            or next((u for p in profiles for u in p.known_usernames), None)
            or "demo_user"
        ).lstrip("@")
        base_url = (
            (profile_urls[0] if profile_urls else None)
            or {
                PlatformSlug.TWITTER: f"https://x.com/{handle}",
                PlatformSlug.INSTAGRAM: f"https://instagram.com/{handle}",
                PlatformSlug.FACEBOOK: f"https://facebook.com/{handle}",
                PlatformSlug.REDDIT: f"https://reddit.com/user/{handle}",
            }[platform_slug]
        ).rstrip("/")
        email_hint = f"{handle}@example.com"
        sim_items = [
            DiscoveredItem(
                external_item_id=f"sim-{platform_slug.value}-profile",
                content_type=ContentType.PROFILE,
                source_url=base_url,
                text_content=f"Simulated {platform_slug.value} profile for @{handle} ({email_hint})",
                author_id=f"sim_uid_{handle}",
                author_handle=handle,
                metadata={"simulated": True},
            ),
            DiscoveredItem(
                external_item_id=f"sim-{platform_slug.value}-post-1",
                content_type=ContentType.POST,
                source_url=f"{base_url}/status/1001",
                text_content=(
                    f"Public post by @{handle} sharing personal contact {email_hint}"
                ),
                author_id=f"sim_uid_{handle}",
                author_handle=handle,
                metadata={"simulated": True},
            ),
        ]
        sim_connector = SimulatedSocialConnector(
            platform_slug=platform_slug,
            priority_order=connector.priority_order,
            simulated_items=sim_items,
            support_delete=True,
            authenticated_handle=handle,
        )
        self._sim_connectors[cache_key] = sim_connector
        return sim_connector

    def _resolve_connector(
        self,
        *,
        user_id: UUID,
        campaign: CampaignRead,
        platform_slug: PlatformSlug,
        decision: RunModeDecision | None = None,
        usernames: list[str] | None = None,
        profile_urls: list[str] | None = None,
    ) -> SocialConnector:
        connector = self._require_connector(platform_slug)
        resolved = decision or self.resolve_campaign_platform_mode(
            user_id=user_id, campaign=campaign, platform_slug=platform_slug
        )
        if not isinstance(connector, BrowserSessionConnector):
            return connector
        if resolved.is_live:
            return connector
        return self._build_demo_simulator(
            user_id=user_id,
            campaign=campaign,
            platform_slug=platform_slug,
            decision=resolved,
            connector=connector,
            usernames=usernames,
            profile_urls=profile_urls,
        )

    def _require_campaign(self, user_id: UUID, campaign_id: UUID) -> CampaignRead:
        campaign = self._repo.get_campaign(user_id, campaign_id)
        if campaign is None:
            self._audit(
                user_id=user_id,
                action="campaign.access",
                resource_type="erasure_campaign",
                resource_id=campaign_id,
                decision="denied",
                reason="Campaign not found or owned by another user.",
            )
            raise ToolAuthorizationError("Campaign not found or unauthorized.")
        return campaign

    def _require_connector(self, platform_slug: PlatformSlug) -> SocialConnector:
        connector = self._connectors.get(platform_slug)
        if connector is None:
            raise ValueError(f"No connector registered for platform {platform_slug.value}.")
        return connector

    def _audit(
        self,
        *,
        user_id: UUID,
        action: str,
        resource_type: str,
        decision: str,
        reason: str = "",
        resource_id: UUID | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._repo.record_audit_log(
            user_id=user_id,
            actor_type="agent",
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            decision=decision,
            reason=redact_secrets(reason),
            metadata=metadata,
        )

    # ------------------------------------------------------------------
    # Discovery Tools
    # ------------------------------------------------------------------

    async def discover_platform_footprints(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        platform_slug: PlatformSlug,
        usernames: list[str] | None = None,
        profile_urls: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Discover profiles and own posts via resolved live or simulated connector."""
        campaign = self._require_campaign(user_id, campaign_id)
        platform = self._repo.get_platform_by_slug(platform_slug)
        if platform is None:
            raise ValueError(f"Unknown platform {platform_slug.value}")

        decision = self.resolve_and_store_run_mode(
            user_id=user_id, campaign=campaign, platform_slug=platform_slug
        )
        connector = self._resolve_connector(
            user_id=user_id,
            campaign=campaign,
            platform_slug=platform_slug,
            decision=decision,
            usernames=usernames,
            profile_urls=profile_urls,
        )
        self._assert_stage_matches_run_mode(
            campaign_id=campaign_id,
            platform_slug=platform_slug,
            stage="discovery",
            stored=decision,
            connector=connector,
        )
        if isinstance(connector, BrowserSessionConnector):
            try:
                connector._sessions.assert_not_blocked(user_id, platform_slug)
            except SessionBlockedError as exc:
                self._audit(
                    user_id=user_id,
                    action="discovery.blocked_cooldown",
                    resource_type="erasure_campaign",
                    resource_id=campaign_id,
                    decision="halted",
                    reason=str(exc),
                )
                raise BrowserChallengeError(
                    LoginOutcome.BLOCKED_BY_PLATFORM, str(exc), None
                ) from exc
            connector._sessions.wipe_expired_sessions(user_id, platform_slug)
        self._rate_limiter.check_and_consume(str(user_id), platform_slug.value)

        raw_connector = self._connectors.get(platform_slug)
        creds = getattr(raw_connector, "_creds", None)
        encryptor = (
            getattr(creds, "_encryptor", None) if creds is not None else None
        ) or self._encryptor
        connected = is_platform_connected(
            self._repo,
            user_id,
            platform_slug,
            encryptor=encryptor,
        )
        vault_row = self._repo.get_vault_status(user_id, platform_slug) if connected else None
        vault_id = vault_row.id if vault_row is not None else None

        discovered_items: list[tuple[DiscoveredItem, UUID | None]] = []
        if decision.is_live or connected or (
            not decision.is_live and isinstance(connector, SimulatedSocialConnector) and campaign.is_simulation
        ):
            try:
                items = await connector.discover_content(user_id=user_id, max_items=50)
                for item in items:
                    discovered_items.append((item, vault_id))
            except BrowserChallengeError:
                self._audit(
                    user_id=user_id,
                    action="discovery.aborted_challenge",
                    resource_type="erasure_campaign",
                    resource_id=campaign_id,
                    decision="aborted",
                    reason=f"Challenge/block during {platform_slug.value} discovery.",
                )
                raise

        for uname in usernames or []:
            profiles = await connector.search_profile(username=uname, user_id=user_id)
            for item in profiles:
                discovered_items.append((item, None))
        for url in profile_urls or []:
            profiles = await connector.search_profile(profile_url=url, user_id=user_id)
            for item in profiles:
                discovered_items.append((item, None))

        sanitized_outputs: list[dict[str, Any]] = []
        for item, item_vault_id in discovered_items:
            preview = create_redacted_preview(item.text_content)
            content_hash = sha256_text(item.text_content or item.source_url)
            fp = self._repo.create_or_update_footprint(
                user_id=user_id,
                campaign_id=campaign_id,
                platform_id=platform.id,
                vault_id=item_vault_id,
                external_item_id=item.external_item_id,
                content_type=item.content_type,
                source_url=item.source_url,
                content_hash=content_hash,
                redacted_preview=preview,
                pii_categories=[],
                match_classification=MatchClassification.REQUIRES_USER_REVIEW,
                confidence_score=0.0,
                removal_strategy=RemovalStrategy.UNSUPPORTED,
                status=LifecycleStatus.DISCOVERED,
            )
            self._repo.add_footprint_evidence(
                user_id=user_id,
                footprint_id=fp.id,
                evidence_type="browser_metadata",
                evidence_payload={
                    "author_id": item.author_id,
                    "author_handle": item.author_handle,
                    "metadata": item.metadata,
                    "raw_text": redact_secrets(item.text_content),
                },
                sha256_digest=content_hash,
            )
            sanitized_outputs.append(
                {
                    "footprint_id": str(fp.id),
                    "external_item_id": fp.external_item_id,
                    "source_url": fp.source_url,
                    "content_type": fp.content_type.value,
                    "untrusted_text": wrap_untrusted_text(
                        item.text_content, source=f"{platform_slug.value}:{fp.id}"
                    ),
                    "author_id": item.author_id,
                    "author_handle": item.author_handle,
                    "metadata": item.metadata,
                    "vault_id": str(item_vault_id) if item_vault_id else None,
                }
            )

        self._audit(
            user_id=user_id,
            action="discovery.platform_sweep",
            resource_type="erasure_campaign",
            resource_id=campaign_id,
            decision="executed",
            metadata={"platform": platform_slug.value, "count": len(sanitized_outputs)},
        )
        return sanitized_outputs

    # ------------------------------------------------------------------
    # Classification Tools
    # ------------------------------------------------------------------

    def classify_and_match_footprint(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID,
        item: DiscoveredItem,
    ) -> FootprintRead:
        """Classify PII and compute conservative identity match score."""
        campaign = self._require_campaign(user_id, campaign_id)
        fp = self._repo.get_footprint(user_id, footprint_id)
        if fp is None or fp.campaign_id != campaign_id:
            raise ToolAuthorizationError("Footprint not found in campaign.")

        plat_map = {p.id: p.slug for p in self._repo.list_platforms()}
        plat_slug = plat_map.get(fp.platform_id)
        decision = (
            self.resolve_campaign_platform_mode(
                user_id=user_id, campaign=campaign, platform_slug=plat_slug
            )
            if plat_slug is not None
            else None
        )
        if decision is not None and plat_slug is not None:
            self._assert_stage_matches_run_mode(
                campaign_id=campaign_id,
                platform_slug=plat_slug,
                stage="classification",
                stored=decision,
            )

        profiles = self._repo.list_identity_profiles(user_id)
        vault_accounts = self._repo.list_vault_statuses(user_id)
        pii_enums = classify_personal_information(item)
        pii = [c.value for c in pii_enums]
        risk_level = assess_sensitivity_risk(pii_enums)
        match_cls, score, signals = match_user_identity(
            item=item,
            identity_profiles=profiles,
            vault_accounts=vault_accounts,
            platform_id=fp.platform_id,
            platform=plat_slug,
        )
        updated = self._repo.update_footprint_fields(
            user_id,
            footprint_id,
            {
                "pii_categories": pii,
                "match_classification": match_cls,
                "confidence_score": score,
                "status": LifecycleStatus.CLASSIFIED,
            },
        )
        assert updated is not None
        self._repo.add_footprint_evidence(
            user_id=user_id,
            footprint_id=footprint_id,
            evidence_type="identity_signal",
            evidence_payload={
                "signals": signals,
                "confidence_score": score,
                "risk_level": risk_level,
            },
            sha256_digest=sha256_text(",".join(signals) or "none"),
        )
        return updated

    def detect_duplicates(self, *, user_id: UUID, campaign_id: UUID) -> dict[UUID, UUID]:
        """Flag duplicate footprints in a campaign."""
        self._require_campaign(user_id, campaign_id)
        fps = self._repo.list_footprints(user_id, campaign_id=campaign_id)
        dups = detect_duplicate_footprints(fps)
        for dup_id, primary_id in dups.items():
            self._repo.update_footprint_fields(user_id, dup_id, {"duplicate_of_id": primary_id})
        return dups

    # ------------------------------------------------------------------
    # Planning Tools
    # ------------------------------------------------------------------

    def check_platform_capabilities(self, platform_slug: PlatformSlug) -> dict[str, Any]:
        connector = self._require_connector(platform_slug)
        return connector.get_capabilities().model_dump(mode="json")

    def retrieve_platform_policy(
        self, *, platform_slug: PlatformSlug, query: str, top_k: int = 3
    ) -> list[dict[str, Any]]:
        """Retrieve supporting policy evidence with provenance metadata (never authorization)."""
        results = self._rag.retrieve_platform_policy(
            platform=platform_slug, query=query, top_k=top_k
        )
        return [
            {
                "platform": r.platform,
                "document_type": r.document_type,
                "title": r.title,
                "untrusted_excerpt": wrap_untrusted_text(
                    r.excerpt, source=f"rag:{r.platform}:{r.document_version}"
                ),
                "source_url": r.source_url,
                "is_official": r.is_official,
                "effective_date": r.effective_date,
                "last_verified_at": r.last_verified_at,
                "document_version": r.document_version,
                "is_stale": r.is_stale,
                "similarity_score": r.similarity_score,
            }
            for r in results
        ]

    def create_removal_plan_for_footprint(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID,
        platform_slug: PlatformSlug,
        request_account_deletion: bool = False,
    ) -> FootprintRead:
        """Deterministically plan 3-step browser-session deletion or guided action."""
        campaign = self._require_campaign(user_id, campaign_id)
        fp = self._repo.get_footprint(user_id, footprint_id)
        if fp is None or fp.campaign_id != campaign_id:
            raise ToolAuthorizationError("Footprint not found in campaign.")

        if fp.match_classification == MatchClassification.FALSE_POSITIVE:
            updated = self._repo.update_footprint_fields(
                user_id,
                footprint_id,
                {
                    "removal_strategy": RemovalStrategy.EXEMPTED,
                    "planned_actions": [{"action": "skip", "reason": "Classified as false_positive"}],
                    "status": LifecycleStatus.EXEMPTED,
                },
            )
            assert updated is not None
            return updated

        caps = self._require_connector(platform_slug).get_capabilities()
        decision = self.resolve_and_store_run_mode(
            user_id=user_id, campaign=campaign, platform_slug=platform_slug
        )
        if not decision.is_live and not request_account_deletion:
            strategy = RemovalStrategy.SIMULATED
            actions = [
                {
                    "action": "simulated_delete",
                    "operation": "delete_post",
                    "mode_reason": decision.reason,
                }
            ]
            status = LifecycleStatus.PLANNED
        elif request_account_deletion:
            strategy = RemovalStrategy.GUIDED_USER_ACTION
            actions = [
                {
                    "action": "account_deletion",
                    "mode": strategy.value,
                    "instructions": [
                        "Open official account deactivation settings on the platform.",
                        "Complete password/MFA confirmation directly on the platform.",
                    ],
                }
            ]
            status = LifecycleStatus.NEEDS_USER_ACTION
        elif decision.is_live and (
            caps.operations.get("own_post_deletion") == CapabilitySupport.SUPPORTED_API
            or not isinstance(self._require_connector(platform_slug), BrowserSessionConnector)
        ):
            strategy = RemovalStrategy.BROWSER_SESSION
            actions = [
                {
                    "action": "browser_3step_delete",
                    "steps": ["open_permalink", "open_menu_delete", "confirm_dialog"],
                    "requires_consent": True,
                }
            ]
            status = LifecycleStatus.PLANNED
        else:
            strategy = RemovalStrategy.GUIDED_USER_ACTION
            actions = [
                {
                    "action": "guided_removal",
                    "platform": platform_slug.value,
                    "reason": "Requires active vault login for browser-session deletion.",
                    "source_url": fp.source_url,
                }
            ]
            status = LifecycleStatus.NEEDS_USER_ACTION

        self._assert_stage_matches_run_mode(
            campaign_id=campaign_id,
            platform_slug=platform_slug,
            stage="planning",
            stored=decision,
            strategy=strategy,
        )

        citations = [
            {
                "title": c["title"],
                "source_url": c["source_url"],
                "document_version": c["document_version"],
                "last_verified_at": c["last_verified_at"],
                "is_official": c["is_official"],
                "is_stale": c["is_stale"],
            }
            for c in self.retrieve_platform_policy(
                platform_slug=platform_slug,
                query="account deletion" if request_account_deletion else "content removal delete post",
                top_k=2,
            )
        ]
        if actions:
            actions[0]["policy_citations"] = citations

        updated = self._repo.update_footprint_fields(
            user_id,
            footprint_id,
            {
                "removal_strategy": strategy,
                "planned_actions": actions,
                "status": status,
            },
        )
        assert updated is not None
        return updated

    # ------------------------------------------------------------------
    # Execution Tools (Consent + Ownership + Idempotency + Budgets)
    # ------------------------------------------------------------------

    async def execute_supported_content_removal(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID,
        consent_id: UUID,
        platform_slug: PlatformSlug,
    ) -> DeletionRequestRead:
        """Execute an authorized 3-step UI deletion with strict deterministic guards."""
        campaign = self._require_campaign(user_id, campaign_id)
        fp = self._repo.get_footprint(user_id, footprint_id)
        if fp is None or fp.campaign_id != campaign_id:
            raise ToolAuthorizationError("Footprint not found.")

        consent: ConsentRead | None = self._repo.get_consent(user_id, consent_id)
        if consent is None:
            self._audit(
                user_id=user_id,
                action="execution.delete_content",
                resource_type="footprint",
                resource_id=footprint_id,
                decision="denied",
                reason="Consent record missing.",
            )
            raise ConsentViolationError("Valid consent record is required.")

        evidence_rows = self._repo.list_footprint_evidence(
            user_id, footprint_id, evidence_type="identity_signal"
        )
        identity_signals: list[str] = []
        if evidence_rows:
            latest_payload = evidence_rows[-1].get("evidence_payload") or {}
            raw_signals = latest_payload.get("signals")
            if isinstance(raw_signals, list):
                identity_signals = [str(s) for s in raw_signals]

        approval_token = (
            self._repo.get_approval_token(user_id, consent.approval_card_id)
            if consent.approval_card_id is not None
            else None
        )

        try:
            validate_content_removal_authorization(
                user_id=user_id,
                campaign_id=campaign_id,
                footprint=fp,
                consent=consent,
                identity_signals=identity_signals,
                approval_token=approval_token,
            )
        except ConsentViolationError as exc:
            self._audit(
                user_id=user_id,
                action="execution.delete_content",
                resource_type="footprint",
                resource_id=footprint_id,
                decision="denied",
                reason=str(exc),
            )
            raise

        decision = self.resolve_and_store_run_mode(
            user_id=user_id, campaign=campaign, platform_slug=platform_slug
        )
        if decision.global_simulation_off and decision.platform_opted_in and not decision.vault_connected:
            raise ToolAuthorizationError(
                f"Cannot execute live browser-session deletion without an active vault login ({decision.reason})."
            )

        exec_mode = (
            ExecutionMode.BROWSER_SESSION if decision.is_live else ExecutionMode.SIMULATED
        )
        connector = self._resolve_connector(
            user_id=user_id,
            campaign=campaign,
            platform_slug=platform_slug,
            decision=decision,
        )
        self._assert_stage_matches_run_mode(
            campaign_id=campaign_id,
            platform_slug=platform_slug,
            stage="execution",
            stored=decision,
            connector=connector,
            exec_mode=exec_mode,
        )

        idem_key = sha256_text(f"{campaign_id}:{footprint_id}:delete_post")
        existing = self._repo.get_deletion_request_by_idempotency(user_id, idem_key)
        if existing is not None:
            return existing

        req = self._repo.create_deletion_request(
            user_id=user_id,
            campaign_id=campaign_id,
            footprint_id=footprint_id,
            consent_id=consent_id,
            vault_id=fp.vault_id,
            execution_mode=exec_mode,
            operation_type=OperationType.DELETE_POST,
            idempotency_key=idem_key,
            status=LifecycleStatus.AUTHORIZED,
        )
        self._repo.add_request_event(
            user_id=user_id,
            deletion_request_id=req.id,
            from_status=None,
            to_status=LifecycleStatus.AUTHORIZED.value,
            actor_type="backend_guard",
        )
        if isinstance(connector, BrowserSessionConnector):
            try:
                connector._sessions.assert_not_blocked(user_id, platform_slug)
            except SessionBlockedError as exc:
                attempt_err = str(exc)
                self._repo.update_deletion_request(
                    user_id,
                    req.id,
                    {
                        "status": LifecycleStatus.BLOCKED_BY_PLATFORM,
                        "last_error_code": "blocked_cooldown_active",
                        "last_error_message": redact_secrets(attempt_err),
                        "next_retry_at": None,
                    },
                )
                self._repo.update_footprint_fields(
                    user_id, footprint_id, {"status": LifecycleStatus.BLOCKED_BY_PLATFORM}
                )
                updated_req = self._repo.get_deletion_request_by_idempotency(user_id, idem_key)
                assert updated_req is not None
                return updated_req
            connector._sessions.wipe_expired_sessions(user_id, platform_slug)

        self._rate_limiter.check_and_consume(str(user_id), platform_slug.value)

        if isinstance(connector, BrowserSessionConnector):
            def _reverify_consent() -> None:
                fresh_consent = self._repo.get_consent(user_id, consent_id)
                if fresh_consent is None:
                    raise ConsentViolationError("Valid consent record is required.")
                fresh_token = (
                    self._repo.get_approval_token(user_id, fresh_consent.approval_card_id)
                    if fresh_consent.approval_card_id is not None
                    else None
                )
                validate_content_removal_authorization(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    footprint=fp,
                    consent=fresh_consent,
                    identity_signals=identity_signals,
                    approval_token=fresh_token,
                )

            attempt = await connector.delete_content(
                user_id=user_id,
                external_item_id=fp.external_item_id or "",
                source_url=fp.source_url,
                consent_verifier=_reverify_consent,
            )
        else:
            attempt = await connector.delete_content(
                user_id=user_id,
                external_item_id=fp.external_item_id or "",
                source_url=fp.source_url,
            )

        if attempt.success:
            next_status = LifecycleStatus.SUBMITTED
            self._repo.update_deletion_request(
                user_id,
                req.id,
                {"status": next_status, "external_request_id": attempt.external_request_id},
            )
            self._repo.update_footprint_fields(user_id, footprint_id, {"status": next_status})
        elif attempt.blocked_by_platform or attempt.login_outcome == LoginOutcome.BLOCKED_BY_PLATFORM:
            next_status = LifecycleStatus.BLOCKED_BY_PLATFORM
            self._repo.update_deletion_request(
                user_id,
                req.id,
                {
                    "status": next_status,
                    "last_error_code": attempt.error_code or "blocked_by_platform",
                    "last_error_message": redact_secrets(attempt.status_note),
                    "next_retry_at": None,
                },
            )
            self._repo.update_footprint_fields(user_id, footprint_id, {"status": next_status})
        elif attempt.requires_user_action or attempt.login_outcome == LoginOutcome.NEEDS_USER:
            next_status = LifecycleStatus.NEEDS_USER_ACTION
            self._repo.update_deletion_request(
                user_id,
                req.id,
                {
                    "status": next_status,
                    "last_error_code": attempt.error_code or "needs_user_challenge",
                    "last_error_message": redact_secrets(attempt.status_note),
                    "next_retry_at": None,
                },
            )
            self._repo.update_footprint_fields(user_id, footprint_id, {"status": next_status})
        else:
            # Zero retry on failed platform mutations: record once and skip
            next_status = LifecycleStatus.FAILED
            self._repo.update_deletion_request(
                user_id,
                req.id,
                {
                    "status": next_status,
                    "last_error_code": attempt.error_code or "mutation_failed",
                    "last_error_message": redact_secrets(attempt.status_note),
                    "next_retry_at": None,
                },
            )
            self._repo.update_footprint_fields(user_id, footprint_id, {"status": next_status})

        self._repo.add_request_event(
            user_id=user_id,
            deletion_request_id=req.id,
            from_status=LifecycleStatus.AUTHORIZED.value,
            to_status=next_status.value,
            actor_type="agent",
            event_payload={
                "error_code": attempt.error_code,
                "note": redact_secrets(attempt.status_note),
            },
        )
        self._audit(
            user_id=user_id,
            action="execution.delete_content",
            resource_type="deletion_request",
            resource_id=req.id,
            decision="executed" if attempt.success else "aborted",
            reason=attempt.status_note,
        )
        updated_req = self._repo.get_deletion_request_by_idempotency(user_id, idem_key)
        assert updated_req is not None
        return updated_req

    # ------------------------------------------------------------------
    # Verification & Workflow Tools
    # ------------------------------------------------------------------

    async def verify_footprint_removal(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        footprint_id: UUID,
        platform_slug: PlatformSlug,
        deletion_request_id: UUID | None = None,
    ) -> VerificationResultRead:
        """Run honest dual-view removal verification."""
        campaign = self._require_campaign(user_id, campaign_id)
        fp = self._repo.get_footprint(user_id, footprint_id)
        if fp is None or fp.campaign_id != campaign_id:
            raise ToolAuthorizationError("Footprint not found.")

        decision = self.resolve_and_store_run_mode(
            user_id=user_id, campaign=campaign, platform_slug=platform_slug
        )
        connector = self._resolve_connector(
            user_id=user_id,
            campaign=campaign,
            platform_slug=platform_slug,
            decision=decision,
        )
        self._assert_stage_matches_run_mode(
            campaign_id=campaign_id,
            platform_slug=platform_slug,
            stage="verification",
            stored=decision,
            connector=connector,
        )
        probe = await connector.verify_item_removal(
            external_item_id=fp.external_item_id,
            source_url=fp.source_url,
            user_id=user_id,
        )
        if decision.is_live and "simulation sandbox dry-run" in (probe.notes or "").lower():
            raise RunModeMismatchError(
                f"Run mode mismatch at stage=verification campaign_id={campaign_id} "
                f"platform={platform_slug.value}: stored mode is 'live' but verification returned a simulated dry-run result."
            )

        check_method = "dual_view"
        result = self._repo.add_verification_result(
            user_id=user_id,
            footprint_id=footprint_id,
            deletion_request_id=deletion_request_id,
            outcome=probe.outcome,
            check_method=check_method,
            http_status=probe.http_status,
            api_confirmed_absent=probe.api_confirmed_absent,
            notes=probe.notes,
        )

        if probe.outcome == VerificationOutcome.CONFIRMED_REMOVED:
            self._repo.update_footprint_fields(
                user_id, footprint_id, {"status": LifecycleStatus.VERIFIED}
            )
            if deletion_request_id:
                self._repo.update_deletion_request(
                    user_id, deletion_request_id, {"status": LifecycleStatus.VERIFIED}
                )
        elif probe.outcome == VerificationOutcome.INCONCLUSIVE:
            self._repo.update_footprint_fields(
                user_id, footprint_id, {"status": LifecycleStatus.INCONCLUSIVE}
            )

        self._audit(
            user_id=user_id,
            action="verification.check",
            resource_type="footprint",
            resource_id=footprint_id,
            decision="executed",
            reason=f"Outcome={probe.outcome.value}",
        )
        return result

    def transition_campaign_status(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        target_status: LifecycleStatus,
    ) -> CampaignRead:
        campaign = self._require_campaign(user_id, campaign_id)
        assert_valid_transition(campaign.status, target_status)
        fps = self._repo.list_footprints(user_id, campaign_id=campaign_id)
        stats = dict(campaign.summary_stats or {})
        stats.update(
            {
                "total_footprints": len(fps),
                "confirmed_matches": sum(
                    1 for f in fps if f.match_classification == MatchClassification.CONFIRMED_MATCH
                ),
                "verified_removals": sum(1 for f in fps if f.status == LifecycleStatus.VERIFIED),
                "needs_user_action": sum(
                    1 for f in fps if f.status == LifecycleStatus.NEEDS_USER_ACTION
                ),
            }
        )
        updated = self._repo.update_campaign_status(
            user_id, campaign_id, target_status, summary_stats=stats
        )
        assert updated is not None
        return updated

"""Shared framework-agnostic 6-agent workflow executor backed by ToolGateway."""

import time
from typing import Any
from uuid import UUID

from agents.shared.schemas.workflow import AgentStageResult, CampaignConsolidatedReport
from backend.database.repositories import TerminatorRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserChallengeError
from backend.schemas.domain import (
    AgentFramework,
    ConsentActionType,
    ContentType,
    LifecycleStatus,
    LoginOutcome,
    MatchClassification,
    PlatformSlug,
    RemovalStrategy,
    VerificationOutcome,
)
from backend.security.consent_guard import ConsentViolationError
from backend.tools.gateway import ToolAuthorizationError, ToolGateway


class SharedAgentToolSet:
    """Framework-neutral facade wrapping ToolGateway methods for both ADK and Foundry."""

    def __init__(self, *, gateway: ToolGateway, repo: TerminatorRepository) -> None:
        self.gateway = gateway
        self.repo = repo

    async def run_discovery_stage(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        platforms: list[PlatformSlug],
        usernames: list[str],
        profile_urls: list[str],
    ) -> tuple[list[dict[str, Any]], AgentStageResult]:
        t0 = time.perf_counter()
        all_discovered: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        aborted_reason: str | None = None

        for slug in platforms:
            try:
                items = await self.gateway.discover_platform_footprints(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    platform_slug=slug,
                    usernames=usernames,
                    profile_urls=profile_urls,
                )
                for item in items:
                    item["platform_slug"] = slug.value
                all_discovered.extend(items)
                tool_calls.append(
                    {"tool": "discover_platform_footprints", "platform": slug.value, "count": len(items)}
                )
            except BrowserChallengeError as exc:
                # Abort immediately on first challenge or block (never retry around it)
                aborted_reason = exc.outcome.value
                tool_calls.append(
                    {"tool": "discover_platform_footprints", "platform": slug.value, "aborted": aborted_reason}
                )
                break

        latency = max(1, int((time.perf_counter() - t0) * 1000))
        return all_discovered, AgentStageResult(
            agent_name="discovery",
            status="completed" if aborted_reason is None else "failed",
            latency_ms=latency,
            tool_calls=tool_calls,
            error_message=aborted_reason,
            summary=f"Discovered {len(all_discovered)} footprints across {len(platforms)} platform(s).",
        )

    def run_classification_stage(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        discovered: list[dict[str, Any]],
    ) -> tuple[list[Any], AgentStageResult]:
        t0 = time.perf_counter()
        classified = []
        tool_calls: list[dict[str, Any]] = []

        for entry in discovered:
            item = DiscoveredItem(
                external_item_id=entry.get("external_item_id"),
                content_type=ContentType(entry["content_type"]),
                source_url=entry["source_url"],
                text_content=entry.get("untrusted_text", ""),
                author_id=entry.get("author_id"),
                author_handle=entry.get("author_handle"),
                metadata=entry.get("metadata", {}),
            )
            fp = self.gateway.classify_and_match_footprint(
                user_id=user_id,
                campaign_id=campaign_id,
                footprint_id=UUID(entry["footprint_id"]),
                item=item,
            )
            classified.append((fp, entry["platform_slug"]))
            tool_calls.append({"tool": "classify_and_match_footprint", "footprint_id": str(fp.id)})

        dups = self.gateway.detect_duplicates(user_id=user_id, campaign_id=campaign_id)
        tool_calls.append({"tool": "detect_duplicate_footprints", "duplicates": len(dups)})
        latency = max(1, int((time.perf_counter() - t0) * 1000))
        return classified, AgentStageResult(
            agent_name="classification",
            latency_ms=latency,
            tool_calls=tool_calls,
            summary=f"Classified {len(classified)} footprints ({len(dups)} duplicates).",
        )

    def run_planning_stage(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        classified: list[tuple[Any, str]],
    ) -> tuple[list[tuple[Any, PlatformSlug]], AgentStageResult]:
        t0 = time.perf_counter()
        planned: list[tuple[Any, PlatformSlug]] = []
        tool_calls: list[dict[str, Any]] = []

        for fp, slug_str in classified:
            slug = PlatformSlug(slug_str)
            self.gateway.check_platform_capabilities(slug)
            updated = self.gateway.create_removal_plan_for_footprint(
                user_id=user_id,
                campaign_id=campaign_id,
                footprint_id=fp.id,
                platform_slug=slug,
            )
            planned.append((updated, slug))
            tool_calls.append(
                {
                    "tool": "create_removal_plan_for_footprint",
                    "footprint_id": str(fp.id),
                    "strategy": updated.removal_strategy.value,
                }
            )

        latency = max(1, int((time.perf_counter() - t0) * 1000))
        return planned, AgentStageResult(
            agent_name="privacy_planning",
            latency_ms=latency,
            tool_calls=tool_calls,
            summary=f"Planned removal strategies for {len(planned)} footprints.",
        )

    async def run_execution_stage(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        planned: list[tuple[Any, PlatformSlug]],
    ) -> tuple[list[tuple[Any, PlatformSlug, UUID | None]], AgentStageResult]:
        t0 = time.perf_counter()
        consents = [
            c
            for c in self.repo.list_consents(user_id, campaign_id)
            if c.action_type == ConsentActionType.CONTENT_REMOVAL and c.revoked_at is None
        ]
        active_consent = consents[-1] if consents else None

        executed: list[tuple[Any, PlatformSlug, UUID | None]] = []
        tool_calls: list[dict[str, Any]] = []
        abort_reason: str | None = None
        touched_platforms: set[PlatformSlug] = set()

        for fp, slug in planned:
            if fp.duplicate_of_id is not None:
                tool_calls.append(
                    {
                        "tool": "execute_supported_content_removal",
                        "footprint_id": str(fp.id),
                        "duplicate_of_id": str(fp.duplicate_of_id),
                        "skipped": "duplicate",
                    }
                )
                continue
            if fp.removal_strategy not in (
                RemovalStrategy.BROWSER_SESSION,
                RemovalStrategy.SIMULATED,
            ):
                continue
            if fp.match_classification != MatchClassification.CONFIRMED_MATCH:
                continue
            if active_consent is None:
                self.repo.update_footprint_fields(
                    user_id, fp.id, {"status": LifecycleStatus.NEEDS_USER_ACTION}
                )
                tool_calls.append(
                    {
                        "tool": "execute_supported_content_removal",
                        "footprint_id": str(fp.id),
                        "result": "awaiting_consent",
                    }
                )
                continue

            touched_platforms.add(slug)
            try:
                req = await self.gateway.execute_supported_content_removal(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    footprint_id=fp.id,
                    consent_id=active_consent.id,
                    platform_slug=slug,
                )
                executed.append((fp, slug, req.id))
                tool_calls.append(
                    {
                        "tool": "execute_supported_content_removal",
                        "footprint_id": str(fp.id),
                        "status": req.status.value,
                    }
                )
                # Abort the whole run immediately on the first challenge or platform block
                if req.status in (
                    LifecycleStatus.NEEDS_USER_ACTION,
                    LifecycleStatus.BLOCKED_BY_PLATFORM,
                ):
                    abort_reason = req.status.value
                    break
            except (ConsentViolationError, ToolAuthorizationError) as exc:
                tool_calls.append(
                    {
                        "tool": "execute_supported_content_removal",
                        "footprint_id": str(fp.id),
                        "denied": str(exc),
                    }
                )

        if abort_reason is None and executed:
            for slug in touched_platforms:
                self.gateway.mark_clean_run_completed(user_id, slug)

        latency = max(1, int((time.perf_counter() - t0) * 1000))
        return executed, AgentStageResult(
            agent_name="deletion_execution",
            latency_ms=latency,
            tool_calls=tool_calls,
            error_message=abort_reason,
            summary=f"Executed {len(executed)} removal attempt(s).",
        )

    async def run_verification_stage(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        executed: list[tuple[Any, PlatformSlug, UUID | None]],
    ) -> tuple[list[Any], AgentStageResult]:
        t0 = time.perf_counter()
        verifications = []
        tool_calls: list[dict[str, Any]] = []

        for fp, slug, req_id in executed:
            res = await self.gateway.verify_footprint_removal(
                user_id=user_id,
                campaign_id=campaign_id,
                footprint_id=fp.id,
                platform_slug=slug,
                deletion_request_id=req_id,
            )
            verifications.append(res)
            tool_calls.append(
                {
                    "tool": "verify_footprint_removal",
                    "footprint_id": str(fp.id),
                    "outcome": res.outcome.value,
                }
            )

        latency = max(1, int((time.perf_counter() - t0) * 1000))
        return verifications, AgentStageResult(
            agent_name="verification",
            latency_ms=latency,
            tool_calls=tool_calls,
            summary=f"Verified {len(verifications)} item(s).",
        )

    def consolidate_report(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        framework: AgentFramework,
        stage_results: list[AgentStageResult],
        verifications: list[Any],
    ) -> CampaignConsolidatedReport:
        fps = self.repo.list_footprints(user_id, campaign_id=campaign_id)
        reqs = self.repo.list_deletion_requests(user_id, campaign_id)

        confirmed_removals = sum(
            1 for v in verifications if v.outcome == VerificationOutcome.CONFIRMED_REMOVED
        )
        pub_inacc = sum(
            1 for v in verifications if v.outcome == VerificationOutcome.PUBLICLY_INACCESSIBLE
        )
        inconclusive = sum(
            1 for v in verifications if v.outcome == VerificationOutcome.INCONCLUSIVE
        )
        still_pub = sum(
            1 for v in verifications if v.outcome == VerificationOutcome.STILL_PUBLICLY_AVAILABLE
        )

        # Check for active browser challenge or block in discovery/execution stages
        aborted_challenge = any(
            s.error_message in (LoginOutcome.NEEDS_USER.value, LifecycleStatus.NEEDS_USER_ACTION.value)
            for s in stage_results
        )
        aborted_block = any(
            s.error_message in (LoginOutcome.BLOCKED_BY_PLATFORM.value, LifecycleStatus.BLOCKED_BY_PLATFORM.value)
            for s in stage_results
        )

        succeeded_count = sum(
            1 for f in fps if f.status in (LifecycleStatus.SUBMITTED, LifecycleStatus.VERIFIED)
        )
        unprocessed_count = sum(
            1
            for f in fps
            if f.removal_strategy in (RemovalStrategy.BROWSER_SESSION, RemovalStrategy.SIMULATED)
            and f.match_classification == MatchClassification.CONFIRMED_MATCH
            and f.status in (LifecycleStatus.PLANNED, LifecycleStatus.NEEDS_USER_ACTION, LifecycleStatus.BLOCKED_BY_PLATFORM)
        )

        if (aborted_challenge or aborted_block) and succeeded_count > 0 and unprocessed_count > 0:
            final_status = LifecycleStatus.PARTIALLY_COMPLETED
        elif aborted_block or any(f.status == LifecycleStatus.BLOCKED_BY_PLATFORM for f in fps):
            final_status = LifecycleStatus.BLOCKED_BY_PLATFORM
        elif aborted_challenge or any(f.status == LifecycleStatus.NEEDS_USER_ACTION for f in fps):
            final_status = LifecycleStatus.NEEDS_USER_ACTION
        elif verifications and confirmed_removals == len(verifications) and unprocessed_count == 0:
            final_status = LifecycleStatus.VERIFIED
        elif inconclusive > 0:
            final_status = LifecycleStatus.INCONCLUSIVE
        elif reqs:
            final_status = LifecycleStatus.SUBMITTED
        else:
            final_status = LifecycleStatus.PLANNED

        self.repo.update_campaign_status(
            user_id,
            campaign_id,
            final_status,
            summary_stats={
                "total_footprints": len(fps),
                "confirmed_matches": sum(
                    1 for f in fps if f.match_classification == MatchClassification.CONFIRMED_MATCH
                ),
                "confirmed_removals": confirmed_removals,
                "needs_user_action": sum(
                    1 for f in fps if f.status == LifecycleStatus.NEEDS_USER_ACTION
                ),
            },
        )

        return CampaignConsolidatedReport(
            campaign_id=campaign_id,
            framework=framework,
            status=final_status,
            total_discovered=len(fps),
            confirmed_matches=sum(
                1 for f in fps if f.match_classification == MatchClassification.CONFIRMED_MATCH
            ),
            possible_matches=sum(
                1
                for f in fps
                if f.match_classification
                in (MatchClassification.POSSIBLE_MATCH, MatchClassification.REQUIRES_USER_REVIEW)
            ),
            false_positives=sum(
                1 for f in fps if f.match_classification == MatchClassification.FALSE_POSITIVE
            ),
            supported_executions=len(reqs),
            guided_user_actions=sum(
                1 for f in fps if f.removal_strategy == RemovalStrategy.GUIDED_USER_ACTION
            ),
            confirmed_removals=confirmed_removals,
            unverified=inconclusive,
            publicly_inaccessible=pub_inacc,
            inconclusive=inconclusive,
            still_publicly_available=still_pub,
            stage_results=stage_results,
        )

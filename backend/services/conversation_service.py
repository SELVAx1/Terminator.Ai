"""Conversational orchestration service delegating strictly to ToolGateway (zero credential/approval authority)."""

import logging
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from agents.shared.contracts.runner import AgentRunner
from agents.shared.orchestration.llm_adapter import (
    LLMAdvisoryError,
    LLMAdvisoryResult,
    run_live_advisory,
)
from agents.shared.schemas.workflow import AgentStageResult
from backend.config import Settings, get_settings
from backend.database.repositories import TerminatorRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserChallengeError
from backend.schemas.domain import (
    AgentFramework,
    CampaignMessageRead,
    ContentType,
    IdentityProfileCreate,
    LifecycleStatus,
    LoginOutcome,
    MatchClassification,
    MessageRole,
    MessageType,
    PlatformSlug,
    RemovalStrategy,
)
from backend.security.encryption import TokenEncryptor
from backend.security.sanitization import redact_secrets, sanitize_challenge_url
from backend.security.vault import RunModeDecision, resolve_run_mode
from backend.services.event_bus import CampaignEventBus
from backend.services.framework_comparison import (
    record_framework_stage,
    summarize_campaign_framework_execution,
)
from backend.services.report_service import build_campaign_report
from backend.tools.gateway import ToolGateway

_HANDLE_RE = re.compile(r"@([A-Za-z0-9_.-]{2,30})")
_URL_RE = re.compile(r"https?://[^\s]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_INPUT_RE = re.compile(
    r"(?i)(?:password|passwd|pwd|otp|totp|2fa\s*code)\s*[:=]"
)
_ACTION_VERB_RE = re.compile(
    r"(?i)\b(?:scan|search|find|discover|lookup|check|delete|remove|erase|unlike|clear|wipe|confirm|start)\b"
)
_DOMAIN_TOPIC_RE = re.compile(
    r"(?i)\b(?:twitter|tweet|x\.com|instagram|insta|ig|facebook|fb|reddit|subreddit|"
    r"privacy|policy|policies|vault|session|cookies?|storagestate|password|login|credential|"
    r"otp|2fa|security|adk|azure|foundry|framework|compare|verify|verification|footprint|"
    r"erasure|deletion|delete|removal|remove|gdpr|cooldown|block(?:ed)?)\b|\bx\b"
)
_SMALL_TALK_EXACT_RE = re.compile(
    r"(?i)^\s*(?:hi+|hello+|hey+|yo+|hola|greetings|good\s+(?:morning|afternoon|evening)|"
    r"thanks?|thank\s+you|thx|ty|cheers|appreciated|bye|goodbye|ok(?:ay)?|cool|nice|"
    r"got\s+it|sounds\s+good|how\s+are\s+you)\s*[!.,?]*\s*$"
)
_SELF_INTRO_RE = re.compile(
    r"(?i)\b(?:who\s+are\s+you|what\s+(?:is|'s)\s+your\s+name|your\s+name|"
    r"what\s+can\s+you\s+do|what\s+do\s+you\s+do|introduce\s+yourself|help\s+me)\b"
)
_QUESTION_START_RE = re.compile(
    r"(?i)^\s*(?:what|how|why|who|when|where|which|can|does|do|is|are|explain|tell|compare)\b"
)
_SANDBOX_ACK_RE = re.compile(
    r"(?i)\b(?:use\s+(?:the\s+)?demo|demo\s+account|continue\s+(?:with\s+|in\s+)?(?:the\s+)?(?:demo|sandbox)|"
    r"run\s+(?:simulated\s+)?(?:demo|sandbox)|acknowledge\s+sandbox|proceed\s+(?:with|in)\s+(?:demo|sandbox))\b"
)
_YES_CONFIRM_RE = re.compile(
    r"(?i)^\s*(?:yes|yep|yeah|sure|ok(?:ay)?|confirm|switch|do\s+it)\s*[!.,]*\s*$"
)
_NO_DECLINE_RE = re.compile(
    r"(?i)^\s*(?:no|nope|cancel|keep(?:\s+current(?:\s+scope)?)?)\s*[!.,]*\s*$"
)
_ADD_PLATFORM_RE = re.compile(
    r"(?i)\b(?:and\s+.+\s+too|also\s+(?:add\s+)?|plus\s+|as\s+well)\b"
)
logger = logging.getLogger(__name__)
PLATFORM_PROFILE_URL_TEMPLATES: dict[PlatformSlug, str] = {
    PlatformSlug.TWITTER: "https://x.com/{handle}",
    PlatformSlug.INSTAGRAM: "https://instagram.com/{handle}",
    PlatformSlug.FACEBOOK: "https://facebook.com/{handle}",
    PlatformSlug.REDDIT: "https://reddit.com/user/{handle}",
}


def build_confirm_profile_url(platform: PlatformSlug, handle: str) -> str:
    clean_handle = handle.lstrip("@") or "demo_user"
    return PLATFORM_PROFILE_URL_TEMPLATES[platform].format(handle=clean_handle)


def _is_small_talk(
    text: str,
    *,
    handles: list[str],
    urls: list[str],
    emails: list[str],
) -> bool:
    """Match greetings, thanks, capabilities, and general non-action chat before domain routing."""
    if handles or urls or emails:
        return False
    stripped = text.strip()
    if not stripped:
        return True
    if _SMALL_TALK_EXACT_RE.match(stripped):
        return True
    if _SELF_INTRO_RE.search(stripped) and not _DOMAIN_TOPIC_RE.search(stripped):
        return True
    if (
        (stripped.endswith("?") or _QUESTION_START_RE.match(stripped))
        and not _DOMAIN_TOPIC_RE.search(stripped)
        and not _ACTION_VERB_RE.search(stripped)
    ):
        return True
    return not _ACTION_VERB_RE.search(stripped) and not _DOMAIN_TOPIC_RE.search(stripped)


def classify_message_intent(
    text: str,
    *,
    explicit_platforms: list[PlatformSlug],
    handles: list[str],
    urls: list[str],
    emails: list[str],
    is_sandbox_ack: bool = False,
) -> Literal["small_talk", "domain_question", "action", "clarify"]:
    """Classify user message intent before executing any connector or discovery work."""
    if is_sandbox_ack:
        return "action"
    if _is_small_talk(text, handles=handles, urls=urls, emails=emails):
        return "small_talk"
    if _is_domain_question(text, handles=handles, urls=urls, emails=emails):
        return "domain_question"
    has_action = bool(_ACTION_VERB_RE.search(text))
    has_target = bool(explicit_platforms or handles or urls or emails)
    if has_action and has_target:
        return "action"
    return "clarify"


def _is_domain_question(
    text: str,
    *,
    handles: list[str],
    urls: list[str],
    emails: list[str],
) -> bool:
    """Match questions specifically about platforms, policies, privacy, or frameworks (RAG path)."""
    if handles or urls or emails:
        return False
    stripped = text.strip()
    return bool(
        (stripped.endswith("?") or _QUESTION_START_RE.match(stripped))
        and _DOMAIN_TOPIC_RE.search(stripped)
    )


def _small_talk_reply_text(text: str) -> str:
    lower = text.strip().lower()
    if any(w in lower for w in ("thank", "thx", "cheers", "appreciated")) or lower.startswith("ty"):
        return (
            "You're welcome! Let me know whenever you want to review platform privacy rules "
            "or start a footprint scan."
        )
    if any(w in lower for w in ("who are you", "your name", "what can you do", "what do you do", "introduce")):
        return (
            "I'm Terminator, a digital footprint and privacy assistant. "
            "I can explain platform removal rules or scan and verify footprint removal across "
            "Twitter (X), Instagram, Facebook, and Reddit when you share an @username or URL."
        )
    if any(g in lower for g in ("bye", "goodbye")):
        return "Goodbye! Return anytime when you want to audit or clean up your social footprints."
    if re.match(r"^(?:hi+|hello+|hey+|yo+|hola|greetings|good)\b", lower):
        return (
            "Hi! I'm Terminator. Ask me anything about Twitter (X), Instagram, Facebook, or Reddit "
            "removal rules, or share an @username or profile URL when you're ready to start a scan."
        )
    return (
        "I'm Terminator, focused on digital footprint discovery and verified removal across "
        "Twitter (X), Instagram, Facebook, and Reddit. Ask a privacy question or share an @username "
        "or profile URL whenever you'd like to begin."
    )


def extract_platforms(text: str, fallback: list[PlatformSlug]) -> list[PlatformSlug]:
    lower = text.lower()
    found: list[PlatformSlug] = []
    if "twitter" in lower or "tweet" in lower or re.search(r"\bx\b", lower):
        found.append(PlatformSlug.TWITTER)
    if "instagram" in lower or re.search(r"\b(?:ig|insta)\b", lower):
        found.append(PlatformSlug.INSTAGRAM)
    if "facebook" in lower or re.search(r"\bfb\b", lower):
        found.append(PlatformSlug.FACEBOOK)
    if "reddit" in lower or "subreddit" in lower:
        found.append(PlatformSlug.REDDIT)
    return found or fallback


_extract_platforms = extract_platforms


class ConversationService:
    """Translates campaign thread messages into ToolGateway calls and typed UI cards."""

    def __init__(
        self,
        *,
        repo: TerminatorRepository,
        gateway: ToolGateway,
        event_bus: CampaignEventBus,
        settings: Settings | None = None,
        runner: AgentRunner | None = None,
        encryptor: TokenEncryptor | None = None,
    ) -> None:
        self._repo = repo
        self._gateway = gateway
        self._bus = event_bus
        self._settings = settings or get_settings()
        self._runner = runner
        self._encryptor = encryptor

    def _resolve_encryptor(self, platform: PlatformSlug) -> TokenEncryptor | None:
        if self._encryptor is not None:
            return self._encryptor
        conn = self._gateway._connectors.get(platform)
        creds = getattr(conn, "_creds", None)
        return getattr(creds, "_encryptor", None) if creds is not None else None

    def _resolve_mode(
        self, *, user_id: UUID, campaign: Any, platform: PlatformSlug, now: datetime
    ) -> RunModeDecision:
        stored = self._gateway.get_stored_run_mode(
            campaign=campaign, platform_slug=platform
        )
        if stored is not None:
            return stored
        stats = (
            campaign.summary_stats
            if isinstance(getattr(campaign, "summary_stats", None), dict)
            else {}
        )
        live_platforms = stats.get("live_platforms", [])
        return resolve_run_mode(
            user_id,
            platform,
            repo=self._repo,
            global_simulation=bool(campaign.is_simulation),
            live_platforms=live_platforms,
            encryptor=self._resolve_encryptor(platform),
            now=now,
        )

    async def _emit(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        role: MessageRole,
        message_type: MessageType,
        payload: dict[str, Any],
    ) -> CampaignMessageRead:
        msg = self._repo.create_campaign_message(
            user_id=user_id,
            campaign_id=campaign_id,
            role=role,
            message_type=message_type,
            payload=payload,
        )
        await self._bus.publish(
            user_id=user_id,
            campaign_id=campaign_id,
            event_type=message_type.value,
            data=msg.model_dump(mode="json"),
        )
        return msg

    async def emit_result_card(
        self, *, user_id: UUID, campaign_id: UUID
    ) -> CampaignMessageRead | None:
        report = build_campaign_report(
            repo=self._repo, user_id=user_id, campaign_id=campaign_id
        )
        if report is None:
            return None
        fw_summary = summarize_campaign_framework_execution(
            repo=self._repo,
            settings=self._settings,
            user_id=user_id,
            campaign_id=campaign_id,
        )
        payload = {
            "campaign_status": report["campaign"]["status"],
            "execution_mode": report.get("execution_mode", "simulated"),
            "counts": report["counts"],
            "blocked_accounts": report.get("blocked_accounts", []),
            "failed_items": report.get("failed_items", []),
            "verifications": report["verifications"],
            "framework_execution": fw_summary,
            "report_download_url": f"/api/v1/campaigns/{campaign_id}/report",
        }
        return await self._emit(
            user_id=user_id,
            campaign_id=campaign_id,
            role=MessageRole.SYSTEM,
            message_type=MessageType.RESULT,
            payload=payload,
        )

    async def _answer_question(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        text: str,
        target_platforms: list[PlatformSlug],
        is_simulation: bool,
    ) -> CampaignMessageRead:
        """Answer general privacy, platform capability, policy, or workflow questions."""
        active_fw = AgentFramework(self._settings.agent_framework) if hasattr(
            self._settings, "agent_framework"
        ) else None
        fw_val = self._settings.agent_framework
        model_name = (
            self._settings.adk_default_model
            if fw_val == "google_adk"
            else self._settings.azure_foundry_model_deployment
        )
        _ = active_fw

        rag_snippets: list[str] = []
        for plat in target_platforms[:2]:
            for doc in self._gateway.retrieve_platform_policy(
                platform_slug=plat, query=text, top_k=1
            ):
                rag_snippets.append(
                    f"[{plat.value} | {doc['title']}]: {doc['untrusted_excerpt'][:260]}"
                )

        system_instruction = (
            "You are speaking directly to the person using Terminator. "
            "Answer only in that voice. "
            "Never mention frameworks, model providers, retry policies, cooldowns, internal component names, "
            "or how the system is built. Use such facts only to answer accurately, never to describe yourself.\n"
            "Never say a post is permanently deleted. "
            "Say it is removed from the account and the platform, "
            "and that copies other people saved or took are outside our control.\n"
            "You are Terminator, an AI Privacy & Digital Footprint Assistant. "
            "Answer the user's question clearly and concisely (max 4 sentences). "
            "Facts you must stay faithful to: "
            "1) Supported social platforms in priority order: Twitter (X), Instagram, Facebook, Reddit. "
            "2) Passwords are NEVER accepted or stored; live access imports a user-exported browser session "
            "(cookies), encrypted at rest and loaded into an isolated browser context. "
            "3) Deletions require clicking the explicit Approval Card button (never authorized by chat text alone), "
            "and verify both public URL and authenticated view before reporting CONFIRMED_REMOVED. "
            f"4) Campaign mode is {'Simulation Sandbox' if is_simulation else 'Live Browser'}."
        )
        prompt = (
            f"User question: {text}\n\n"
            f"Retrieved official policy context:\n" + ("\n".join(rag_snippets) or "None matched.")
        )

        try:
            advisory = await run_live_advisory(
                framework=(
                    AgentFramework.AZURE_FOUNDRY
                    if fw_val == "azure_foundry"
                    else AgentFramework.GOOGLE_ADK
                ),
                model_name=model_name,
                system_instruction=system_instruction,
                prompt=prompt,
                settings=self._settings,
            )
        except LLMAdvisoryError:
            logger.warning("Advisory LLM call failed; using deterministic fallback answer.")
            advisory = LLMAdvisoryResult(text="")

        reply_text = advisory.text
        if not reply_text:
            lower = text.lower()
            if any(w in lower for w in ("vault", "session", "cookie", "login", "password", "credential", "otp", "security")):
                reply_text = (
                    "Terminator never requests or stores social media passwords. In Live mode, "
                    "you import an authenticated browser session (cookies/storageState) through the Secure Import link; "
                    "it is validated, health-probed in an isolated 0700 directory, and encrypted with Fernet."
                )
            elif any(w in lower for w in ("adk", "azure", "foundry", "framework", "compare")):
                reply_text = (
                    "Terminator uses a shared deterministic pipeline for all safety-critical steps — "
                    "ownership checks, consent enforcement, and post-removal verification — "
                    "with an AI advisory layer for planning and explanations."
                )
            elif rag_snippets:
                clean_excerpt = re.sub(
                    r"</?untrusted_(?:content|data)[^>]*>", "", rag_snippets[0]
                )
                clean_excerpt = re.sub(r"\s*#+\s*", " ", clean_excerpt).strip()
                reply_text = (
                    f"Based on official platform policy & Terminator's connector capabilities: "
                    f"{clean_excerpt} When you're ready, share a @username or tell me which platform to scan — "
                    "nothing is deleted until you explicitly click Approve on an Approval Card."
                )
            else:
                reply_text = (
                    "I help discover personal footprints across Twitter (X), Instagram, Facebook, and Reddit, "
                    "verify ownership, plan removals, and confirm deletion with dual-view evidence. "
                    "Ask any question about platform rules or privacy safety, or tell me an @username or URL to scan."
                )

        primary_plat = target_platforms[0] if target_platforms else PlatformSlug.TWITTER
        plat_label = (
            "Twitter (X)" if primary_plat == PlatformSlug.TWITTER else primary_plat.value.title()
        )
        offer_line = f"Want me to scan your {plat_label} account and prepare an approval card?"
        if offer_line.lower() not in reply_text.lower() and "want me to" not in reply_text.lower():
            reply_text = f"{reply_text.rstrip()} {offer_line}"

        return await self._emit(
            user_id=user_id,
            campaign_id=campaign_id,
            role=MessageRole.AGENT,
            message_type=MessageType.AGENT_QUESTION,
            payload={
                "prompt": reply_text,
                "expected_fields": ["platforms", "usernames", "profile_urls"],
                "quick_replies": [
                    f"Scan my {plat_label} posts",
                    "How does browser session import protect my privacy?",
                    "Scan Instagram and Reddit footprints",
                ],
            },
        )

    async def _reply_small_talk(
        self, *, user_id: UUID, campaign_id: UUID, text: str
    ) -> CampaignMessageRead:
        """Return a short conversational reply with zero cards, vault checks, or connectors."""
        return await self._emit(
            user_id=user_id,
            campaign_id=campaign_id,
            role=MessageRole.AGENT,
            message_type=MessageType.AGENT_QUESTION,
            payload={
                "prompt": _small_talk_reply_text(text),
                "expected_fields": [],
                "quick_replies": [],
            },
        )

    async def process_user_message(
        self,
        *,
        user_id: UUID,
        campaign_id: UUID,
        text: str,
    ) -> list[CampaignMessageRead]:
        """Handle a user chat turn safely. Never accepts credentials or creates deletion consent."""
        campaign = self._repo.get_campaign(user_id, campaign_id)
        if campaign is None:
            raise LookupError("Campaign not found.")

        # Reject/scrub inline secrets so passwords/OTPs never enter chat history or models
        if _SECRET_INPUT_RE.search(text):
            await self._emit(
                user_id=user_id,
                campaign_id=campaign_id,
                role=MessageRole.USER,
                message_type=MessageType.USER_ANSWER,
                payload={"text": redact_secrets(text)},
            )
            warn = await self._emit(
                user_id=user_id,
                campaign_id=campaign_id,
                role=MessageRole.AGENT,
                message_type=MessageType.AGENT_QUESTION,
                payload={
                    "prompt": (
                        "Never type passwords, cookies, or OTP codes in chat. Use the Secure Session "
                        "Import card when prompted."
                    ),
                    "expected_fields": [],
                    "quick_replies": [],
                },
            )
            return [warn]

        user_msg = await self._emit(
            user_id=user_id,
            campaign_id=campaign_id,
            role=MessageRole.USER,
            message_type=MessageType.USER_ANSWER,
            payload={"text": text},
        )
        emitted: list[CampaignMessageRead] = [user_msg]

        # Extract conversational identity hints (usernames / profile URLs / emails)
        handles = _HANDLE_RE.findall(text)
        urls = _URL_RE.findall(text)
        emails = _EMAIL_RE.findall(text)

        # Check prior connection-gate notices & sandbox acknowledgements in thread history
        history = self._repo.list_campaign_messages(user_id, campaign_id)
        pending_sandbox_platforms: list[PlatformSlug] = []
        prior_live_connect_platforms: set[PlatformSlug] = set()
        acknowledged_sandbox_platforms: set[PlatformSlug] = set()
        for hmsg in history[:-1]:  # Exclude the user_msg just emitted above
            if hmsg.message_type == MessageType.SECURE_ENTRY_LINK:
                pslug_raw = str(hmsg.payload.get("platform", "")).strip()
                action_raw = str(hmsg.payload.get("action", "")).strip()
                if pslug_raw in PlatformSlug._value2member_map_:
                    pslug = PlatformSlug(pslug_raw)
                    if action_raw == "sandbox_demo_notice":
                        pending_sandbox_platforms.append(pslug)
                    elif action_raw == "import_session":
                        prior_live_connect_platforms.add(pslug)
            elif (
                hmsg.message_type == MessageType.USER_ANSWER
                and _SANDBOX_ACK_RE.search(str(hmsg.payload.get("text", "")))
                and pending_sandbox_platforms
            ):
                acknowledged_sandbox_platforms.update(pending_sandbox_platforms)

        is_sandbox_ack = bool(pending_sandbox_platforms) and bool(_SANDBOX_ACK_RE.search(text))
        if is_sandbox_ack:
            acknowledged_sandbox_platforms.update(pending_sandbox_platforms)

        stats = campaign.summary_stats if isinstance(campaign.summary_stats, dict) else {}
        pending_scope_raw = stats.get("pending_scope_platforms")
        if isinstance(pending_scope_raw, list) and pending_scope_raw:
            pending_scope = [
                PlatformSlug(p)
                for p in pending_scope_raw
                if p in PlatformSlug._value2member_map_
            ]
            if pending_scope and _YES_CONFIRM_RE.match(text):
                campaign = (
                    self._repo.update_campaign_platforms(user_id, campaign_id, pending_scope)
                    or campaign
                )
                campaign = (
                    self._repo.update_campaign_summary_stats(
                        user_id, campaign_id, {"pending_scope_platforms": None}
                    )
                    or campaign
                )
                scope_label = " + ".join(p.value for p in pending_scope)
                emitted.append(
                    await self._emit(
                        user_id=user_id,
                        campaign_id=campaign_id,
                        role=MessageRole.AGENT,
                        message_type=MessageType.AGENT_QUESTION,
                        payload={
                            "prompt": f"Switched campaign scope to {scope_label}.",
                            "expected_fields": ["action"],
                            "quick_replies": [f"Scan my {pending_scope[0].value.title()} posts"],
                        },
                    )
                )
                return emitted
            if _NO_DECLINE_RE.match(text):
                self._repo.update_campaign_summary_stats(
                    user_id, campaign_id, {"pending_scope_platforms": None}
                )
                emitted.append(
                    await self._emit(
                        user_id=user_id,
                        campaign_id=campaign_id,
                        role=MessageRole.AGENT,
                        message_type=MessageType.AGENT_QUESTION,
                        payload={
                            "prompt": "Okay, keeping the current campaign scope.",
                            "expected_fields": ["action"],
                            "quick_replies": [],
                        },
                    )
                )
                return emitted

        # 1. Small-talk / greetings branch ahead of platform extraction, vault checks, and scans
        if not is_sandbox_ack and _is_small_talk(text, handles=handles, urls=urls, emails=emails):
            reply = await self._reply_small_talk(
                user_id=user_id,
                campaign_id=campaign_id,
                text=text,
            )
            emitted.append(reply)
            return emitted

        default_platforms = (
            pending_sandbox_platforms
            if is_sandbox_ack
            else ([PlatformSlug(p) for p in campaign.target_platforms] or [PlatformSlug.TWITTER])
        )
        explicit_platforms = extract_platforms(text, [])
        if explicit_platforms:
            # Track last-mentioned platform without mutating campaign.target_platforms on passing mentions
            campaign = (
                self._repo.update_campaign_summary_stats(
                    user_id, campaign_id, {"last_mentioned_platform": explicit_platforms[-1].value}
                )
                or campaign
            )
        target_platforms = explicit_platforms or default_platforms

        # Propose additive scope changes (e.g. "and twitter too") and wait for one-word "yes"
        if explicit_platforms and _ADD_PLATFORM_RE.search(text) and not _ACTION_VERB_RE.search(text):
            base_slugs = [
                PlatformSlug(p)
                for p in (campaign.target_platforms or [])
                if p in PlatformSlug._value2member_map_
            ]
            last_plat_raw = stats.get("last_mentioned_platform")
            if (
                not base_slugs
                and isinstance(last_plat_raw, str)
                and last_plat_raw in PlatformSlug._value2member_map_
            ):
                base_slugs = [PlatformSlug(last_plat_raw)]
            proposed = list(dict.fromkeys([*base_slugs, *explicit_platforms]))
            if [p.value for p in proposed] != list(campaign.target_platforms or []):
                self._repo.update_campaign_summary_stats(
                    user_id,
                    campaign_id,
                    {"pending_scope_platforms": [p.value for p in proposed]},
                )
                scope_label = " + ".join(p.value for p in proposed)
                emitted.append(
                    await self._emit(
                        user_id=user_id,
                        campaign_id=campaign_id,
                        role=MessageRole.AGENT,
                        message_type=MessageType.AGENT_QUESTION,
                        payload={
                            "prompt": f"Switch to {scope_label}?",
                            "expected_fields": ["scope_confirmation"],
                            "quick_replies": ["Yes", "Keep current scope"],
                        },
                    )
                )
                return emitted

        # 2. Platform / privacy Q&A (RAG policy path) and clarify fallback
        intent = classify_message_intent(
            text,
            explicit_platforms=explicit_platforms,
            handles=handles,
            urls=urls,
            emails=emails,
            is_sandbox_ack=is_sandbox_ack,
        )
        if intent == "domain_question":
            reply = await self._answer_question(
                user_id=user_id,
                campaign_id=campaign_id,
                text=text,
                target_platforms=target_platforms,
                is_simulation=campaign.is_simulation,
            )
            emitted.append(reply)
            return emitted
        if intent == "clarify":
            has_action = bool(_ACTION_VERB_RE.search(text))
            has_platform = bool(explicit_platforms)
            if has_action and not has_platform:
                prompt_text = (
                    "Which platform would you like me to check — Twitter (X), Instagram, Facebook, "
                    "or Reddit? Share the platform and an @username or URL when ready."
                )
            elif has_platform and not has_action:
                pname = explicit_platforms[0].value.title()
                prompt_text = (
                    f"Got it — {pname}. Would you like me to scan your {pname} posts for removal, "
                    f"or answer a question about {pname} deletion rules?"
                )
            else:
                prompt_text = (
                    "Tell me both the platform (Twitter/X, Instagram, Facebook, or Reddit) and what "
                    "you'd like to do (e.g. 'scan my Instagram posts'), and I'll take it from there."
                )
            emitted.append(
                await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.AGENT,
                    message_type=MessageType.AGENT_QUESTION,
                    payload={
                        "prompt": prompt_text,
                        "expected_fields": ["platforms", "action"],
                        "quick_replies": [
                            "Scan my Instagram posts",
                            "Scan my Twitter (X) handle @demo_user",
                        ],
                    },
                )
            )
            return emitted

        if handles or urls or emails:
            self._repo.create_identity_profile(
                user_id,
                IdentityProfileCreate(
                    profile_label="Chat Identity Hint",
                    known_usernames=handles,
                    known_profile_urls=urls,
                    emails=emails,
                ),
            )

        # 3. Connection before discovery (single run-mode resolver across live & simulation)
        now = datetime.now(UTC)
        decisions: dict[PlatformSlug, RunModeDecision] = {}
        for p in target_platforms:
            dec = self._resolve_mode(user_id=user_id, campaign=campaign, platform=p, now=now)
            decisions[p] = dec
            logger.info(
                "run_mode stage=conversation campaign_id=%s platform=%s mode=%s reason=%s",
                campaign_id,
                p.value,
                dec.mode,
                dec.reason,
            )

        if campaign.is_simulation:
            unconnected_unacked = [
                p
                for p in target_platforms
                if not decisions[p].vault_connected and p not in acknowledged_sandbox_platforms
            ]
            if unconnected_unacked:
                newly_unconnected = [
                    p for p in unconnected_unacked if p not in pending_sandbox_platforms
                ]
                if newly_unconnected:
                    plat = newly_unconnected[0]
                    pname = plat.value.title()
                    sandbox_msg = await self._emit(
                        user_id=user_id,
                        campaign_id=campaign_id,
                        role=MessageRole.AGENT,
                        message_type=MessageType.SECURE_ENTRY_LINK,
                        payload={
                            "platform": plat.value,
                            "action": "sandbox_demo_notice",
                            "secure_url": f"/vault/secure-entry?platform={plat.value}&campaign_id={campaign_id}",
                            "vault_status": "simulation_unconnected",
                            "sandbox_ack_text": f"Use demo account ({plat.value} sandbox)",
                            "execution_mode": decisions[plat].mode,
                            "mode_reason": decisions[plat].reason,
                            "message": (
                                f"Simulation Sandbox Mode uses a simulated demo account for {pname} "
                                f"(not your real {pname} account). Connect your real session or continue "
                                "with the demo account to run simulated discovery."
                            ),
                        },
                    )
                    emitted.append(sandbox_msg)
                    return emitted

                plat = unconnected_unacked[0]
                pname = plat.value.title()
                reminder = await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.AGENT,
                    message_type=MessageType.AGENT_QUESTION,
                    payload={
                        "prompt": (
                            f"Your {pname} session is not connected yet. Connect your real {pname} account "
                            f"from Platform Session Vault or choose the demo sandbox option below to proceed."
                        ),
                        "expected_fields": ["vault_connection"],
                        "quick_replies": [f"Use demo account ({plat.value} sandbox)"],
                    },
                )
                emitted.append(reminder)
                return emitted

        if not campaign.is_simulation and all(decisions[p].needs_setup for p in target_platforms):
            missing_names = ", ".join(p.value.title() for p in target_platforms)
            emitted.append(
                await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.SYSTEM,
                    message_type=MessageType.PROGRESS_UPDATE,
                    payload={
                        "stage": "discovery",
                        "status": "needs_setup",
                        "execution_mode": "needs_setup",
                        "mode_reason": decisions[target_platforms[0]].reason,
                        "message": (
                            f"Setup required: Live mode is enabled, but no platform is opted in "
                            f"for {missing_names}. Opt in under Live Mode Opt-In (or turn "
                            f"Simulation Sandbox Mode back on) before running discovery."
                        ),
                    },
                )
            )
            return emitted

        live_targets = [
            p
            for p in target_platforms
            if decisions[p].global_simulation_off and decisions[p].platform_opted_in
        ]

        if live_targets:
            blocked_sessions: list[Any] = []
            for sess in self._repo.list_browser_sessions(user_id):
                if (
                    sess.platform_slug in live_targets
                    and sess.session_status == "blocked"
                    and sess.cooldown_until is not None
                    and sess.cooldown_until > now
                ):
                    blocked_sessions.append(sess)

            if blocked_sessions:
                first = blocked_sessions[0]
                pname = first.platform_slug.value.title() if first.platform_slug else "Platform"
                emitted.append(
                    await self._emit(
                        user_id=user_id,
                        campaign_id=campaign_id,
                        role=MessageRole.SYSTEM,
                        message_type=MessageType.PROGRESS_UPDATE,
                        payload={
                            "stage": "discovery",
                            "status": "blocked_by_platform",
                            "platform": first.platform_slug.value if first.platform_slug else None,
                            "block_type": first.block_type or "platform_block",
                            "detected_at": first.detected_at.isoformat() if first.detected_at else None,
                            "cooldown_until": first.cooldown_until.isoformat() if first.cooldown_until else None,
                            "message": (
                                f"{pname} is in a cooldown window due to "
                                f"{first.block_type or 'platform_block'}. "
                                f"No actions attempted; you can resume after {first.cooldown_until.isoformat()}."
                            ),
                        },
                    )
                )
                return emitted

            missing_platforms = [p for p in live_targets if not decisions[p].vault_connected]
            if missing_platforms:
                newly_missing = [
                    p for p in missing_platforms if p not in prior_live_connect_platforms
                ]
                if newly_missing:
                    plat = newly_missing[0]
                    sec_msg = await self._emit(
                        user_id=user_id,
                        campaign_id=campaign_id,
                        role=MessageRole.AGENT,
                        message_type=MessageType.SECURE_ENTRY_LINK,
                        payload={
                            "platform": plat.value,
                            "action": "import_session",
                            "secure_url": f"/vault/secure-entry?platform={plat.value}&campaign_id={campaign_id}",
                            "expires_at": (now + timedelta(minutes=10)).isoformat(),
                            "vault_status": "missing",
                            "execution_mode": decisions[plat].mode,
                            "mode_reason": decisions[plat].reason,
                        },
                    )
                    emitted.append(sec_msg)
                    return emitted

                plat = missing_platforms[0]
                pname = plat.value.title()
                reminder = await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.AGENT,
                    message_type=MessageType.AGENT_QUESTION,
                    payload={
                        "prompt": (
                            f"Your {pname} session is not active in Credential Vault yet. "
                            f"Open Platform Session Vault to finish connecting {pname}, then resend your request."
                        ),
                        "expected_fields": ["vault_connection"],
                        "quick_replies": [],
                    },
                )
                emitted.append(reminder)
                return emitted

        # Run Discovery -> Classification -> Planning via existing ToolGateway
        has_authenticated_live_session = any(decisions[p].is_live for p in target_platforms)
        primary_decision = decisions[target_platforms[0]]
        discovery_start_msg = (
            "Starting authenticated discovery across selected platforms..."
            if has_authenticated_live_session
            else "Starting simulated discovery (demo account)"
        )
        emitted.append(
            await self._emit(
                user_id=user_id,
                campaign_id=campaign_id,
                role=MessageRole.SYSTEM,
                message_type=MessageType.PROGRESS_UPDATE,
                payload={
                    "stage": "discovery",
                    "status": "running",
                    "execution_mode": "live" if has_authenticated_live_session else "simulated",
                    "mode_reason": primary_decision.reason,
                    "counts": {"processed": 0, "total": len(target_platforms)},
                    "message": discovery_start_msg,
                },
            )
        )

        t_disc = time.perf_counter()
        discovered_entries: list[tuple[dict[str, Any], PlatformSlug]] = []
        for idx, slug in enumerate(target_platforms, start=1):
            try:
                items = await self._gateway.discover_platform_footprints(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    platform_slug=slug,
                    usernames=handles,
                    profile_urls=urls,
                )
                for entry in items:
                    discovered_entries.append((entry, slug))
                emitted.append(
                    await self._emit(
                        user_id=user_id,
                        campaign_id=campaign_id,
                        role=MessageRole.SYSTEM,
                        message_type=MessageType.PROGRESS_UPDATE,
                        payload={
                            "stage": "discovery",
                            "status": "completed",
                            "counts": {"processed": idx, "total": len(target_platforms)},
                            "message": f"Discovered {len(items)} item(s) on {slug.value}.",
                        },
                    )
                )
            except BrowserChallengeError as exc:
                record_framework_stage(
                    repo=self._repo,
                    settings=self._settings,
                    user_id=user_id,
                    campaign_id=campaign_id,
                    stage=AgentStageResult(
                        agent_name="discovery",
                        status="failed",
                        latency_ms=max(1, int((time.perf_counter() - t_disc) * 1000)),
                        error_message=exc.outcome.value,
                        tool_calls=[{"tool": "discover_platform_footprints", "platform": slug.value}],
                    ),
                )
                if exc.outcome == LoginOutcome.NEEDS_USER:
                    emitted.append(
                        await self._emit(
                            user_id=user_id,
                            campaign_id=campaign_id,
                            role=MessageRole.SYSTEM,
                            message_type=MessageType.CHALLENGE_CARD,
                            payload={
                                "platform": slug.value,
                                "reason": exc.reason,
                                "sanitized_url": sanitize_challenge_url(exc.url or ""),
                                "session_status": "needs_user",
                                "live_session_url": f"/sessions/{slug.value}/challenge",
                            },
                        )
                    )
                else:
                    is_block = exc.outcome == LoginOutcome.BLOCKED_BY_PLATFORM
                    emitted.append(
                        await self._emit(
                            user_id=user_id,
                            campaign_id=campaign_id,
                            role=MessageRole.SYSTEM,
                            message_type=MessageType.PROGRESS_UPDATE,
                            payload={
                                "stage": "discovery",
                                "status": "blocked_by_platform" if is_block else "failed",
                                "counts": {"processed": idx - 1, "total": len(target_platforms)},
                                "message": (
                                    f"Blocked by {slug.value}: {exc.reason}"
                                    if is_block
                                    else f"{slug.value.title()} login/session failed: {exc.reason}"
                                ),
                            },
                        )
                    )
                return emitted

        if not discovered_entries:
            emitted.append(
                await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.AGENT,
                    message_type=MessageType.AGENT_QUESTION,
                    payload={
                        "prompt": (
                            "No footprints were returned yet. Share any @usernames or profile URLs "
                            "to search, or verify your platform session."
                        ),
                        "expected_fields": ["usernames", "profile_urls"],
                        "quick_replies": ["Scan my feed again"],
                    },
                )
            )
            return emitted

        record_framework_stage(
            repo=self._repo,
            settings=self._settings,
            user_id=user_id,
            campaign_id=campaign_id,
            stage=AgentStageResult(
                agent_name="discovery",
                latency_ms=max(1, int((time.perf_counter() - t_disc) * 1000)),
                tool_calls=[
                    {
                        "tool": "discover_platform_footprints",
                        "platforms": [s.value for s in target_platforms],
                        "count": len(discovered_entries),
                    }
                ],
            ),
        )

        # Classify & Plan, emitting one discovered_item_card per unique footprint_id
        t_plan = time.perf_counter()
        eligible_for_approval: list[dict[str, Any]] = []
        unconfirmed_platforms: list[PlatformSlug] = []
        seen_footprint_ids: set[str] = set()
        for entry, slug in discovered_entries:
            fid_str = str(entry["footprint_id"])
            if fid_str in seen_footprint_ids:
                continue
            seen_footprint_ids.add(fid_str)
            item = DiscoveredItem(
                external_item_id=entry.get("external_item_id"),
                content_type=ContentType(entry["content_type"]),
                source_url=entry["source_url"],
                text_content=entry.get("untrusted_text", ""),
                author_id=entry.get("author_id"),
                author_handle=entry.get("author_handle"),
                metadata=entry.get("metadata", {}),
            )
            fp = self._gateway.classify_and_match_footprint(
                user_id=user_id,
                campaign_id=campaign_id,
                footprint_id=UUID(entry["footprint_id"]),
                item=item,
            )
            fp = self._gateway.create_removal_plan_for_footprint(
                user_id=user_id,
                campaign_id=campaign_id,
                footprint_id=fp.id,
                platform_slug=slug,
            )
            is_confirmed = fp.match_classification == MatchClassification.CONFIRMED_MATCH
            if fp.match_classification == MatchClassification.FALSE_POSITIVE:
                card_status_badge = "excluded"
                card_strategy: str | None = None
            elif not is_confirmed:
                card_status_badge = "requires_user_review"
                card_strategy = None
            else:
                card_status_badge = f"{fp.match_classification.value}"
                card_strategy = (
                    fp.removal_strategy.value
                    if fp.removal_strategy != RemovalStrategy.EXEMPTED
                    else None
                )

            card_decision = decisions.get(slug) or self._resolve_mode(
                user_id=user_id, campaign=campaign, platform=slug, now=now
            )
            card_payload: dict[str, Any] = {
                "footprint_id": str(fp.id),
                "platform": slug.value,
                "platform_code": slug.value,
                "content_type": fp.content_type.value,
                "source_url": fp.source_url,
                "redacted_preview": fp.redacted_preview or fp.source_url,
                "pii_categories": fp.pii_categories,
                "match_classification": fp.match_classification.value,
                "confidence_score": fp.confidence_score,
                "status_badge": card_status_badge,
                "execution_mode": card_decision.mode,
                "mode_reason": card_decision.reason,
            }
            if card_strategy is not None:
                card_payload["removal_strategy"] = card_strategy

            emitted.append(
                await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.SYSTEM,
                    message_type=MessageType.DISCOVERED_ITEM_CARD,
                    payload=card_payload,
                )
            )
            if not is_confirmed:
                unconfirmed_platforms.append(slug)
            ev_rows = self._repo.list_footprint_evidence(
                user_id, fp.id, evidence_type="identity_signal"
            )
            latest_signals = (
                (ev_rows[-1].get("evidence_payload") or {}).get("signals", [])
                if ev_rows
                else []
            )
            has_handle_match = "authenticated_handle_match" in set(latest_signals)
            if (
                is_confirmed
                and has_handle_match
                and fp.removal_strategy
                in (RemovalStrategy.BROWSER_SESSION, RemovalStrategy.SIMULATED)
            ):
                eligible_for_approval.append(
                    {
                        "footprint_id": str(fp.id),
                        "platform": slug.value,
                        "redacted_preview": fp.redacted_preview or fp.source_url,
                        "strategy": fp.removal_strategy.value,
                        "execution_mode": card_decision.mode,
                        "confidence_score": fp.confidence_score,
                    }
                )

        self._gateway.detect_duplicates(user_id=user_id, campaign_id=campaign_id)
        latest_camp = self._repo.get_campaign(user_id, campaign_id)
        cur_status = latest_camp.status if latest_camp else campaign.status
        if cur_status == LifecycleStatus.DISCOVERED:
            self._gateway.transition_campaign_status(
                user_id=user_id, campaign_id=campaign_id, target_status=LifecycleStatus.CLASSIFIED
            )
            cur_status = LifecycleStatus.CLASSIFIED
        if cur_status == LifecycleStatus.CLASSIFIED:
            self._gateway.transition_campaign_status(
                user_id=user_id, campaign_id=campaign_id, target_status=LifecycleStatus.PLANNED
            )

        plan_latency = max(1, int((time.perf_counter() - t_plan) * 1000))
        record_framework_stage(
            repo=self._repo,
            settings=self._settings,
            user_id=user_id,
            campaign_id=campaign_id,
            stage=AgentStageResult(
                agent_name="classification",
                latency_ms=max(1, plan_latency // 2),
                tool_calls=[
                    {
                        "tool": "classify_and_match_footprint",
                        "unique_items": len(seen_footprint_ids),
                    }
                ],
            ),
        )
        record_framework_stage(
            repo=self._repo,
            settings=self._settings,
            user_id=user_id,
            campaign_id=campaign_id,
            stage=AgentStageResult(
                agent_name="privacy_planning",
                latency_ms=max(1, plan_latency - (plan_latency // 2)),
                tool_calls=[
                    {
                        "tool": "create_removal_plan_for_footprint",
                        "eligible_for_approval": len(eligible_for_approval),
                    }
                ],
            ),
        )

        # Mint one-shot confirm_token bound strictly to eligible footprint_ids
        if eligible_for_approval:
            raw_token = secrets.token_urlsafe(32)
            expires_at = datetime.now(UTC) + timedelta(minutes=30)
            approval_card_id = self._repo.create_approval_token(
                user_id=user_id,
                campaign_id=campaign_id,
                raw_token=raw_token,
                footprint_ids=[UUID(item["footprint_id"]) for item in eligible_for_approval],
                expires_at=expires_at,
                action_type="content_removal",
            )
            emitted.append(
                await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.SYSTEM,
                    message_type=MessageType.APPROVAL_CARD,
                    payload={
                        "campaign_id": str(campaign_id),
                        "approval_card_id": str(approval_card_id),
                        "confirm_token": raw_token,
                        "action_type": "content_removal",
                        "expires_at": expires_at.isoformat(),
                        "items": eligible_for_approval,
                        "status": "pending",
                    },
                )
            )
        else:
            known_handles = [
                u for p in self._repo.list_identity_profiles(user_id) for u in p.known_usernames
            ]
            discovered_handles = [
                str(e.get("author_handle"))
                for e, _s in discovered_entries
                if e.get("author_handle")
            ]
            sample_handle = (
                handles[0]
                if handles
                else (known_handles[0] if known_handles else (discovered_handles[0] if discovered_handles else "demo_user"))
            )
            confirm_plats = list(dict.fromkeys(unconfirmed_platforms or target_platforms))
            confirm_quick_replies = [
                f"Confirm @{sample_handle.lstrip('@')} {build_confirm_profile_url(plat, sample_handle)}"
                for plat in confirm_plats
            ]
            emitted.append(
                await self._emit(
                    user_id=user_id,
                    campaign_id=campaign_id,
                    role=MessageRole.AGENT,
                    message_type=MessageType.AGENT_QUESTION,
                    payload={
                        "prompt": (
                            "Possible matches were found, but a username alone cannot confirm identity. "
                            "Provide a profile URL or email address (or complete live login) so I can confirm "
                            "ownership and build an Approval Card."
                        ),
                        "expected_fields": ["profile_urls", "emails"],
                        "quick_replies": confirm_quick_replies,
                    },
                )
            )

        return emitted

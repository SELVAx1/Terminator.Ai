"""Phase 6 tests for RAG knowledge base ingestion, freshness, citations, and classification."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from cryptography.fernet import Fernet

from backend.database.repositories import InMemoryRepository
from backend.integrations.social_media.base import DiscoveredItem
from backend.integrations.social_media.browser.connector import BrowserSessionConnector
from backend.integrations.social_media.browser.selectors import INSTAGRAM_SELECTORS
from backend.integrations.social_media.browser.session_manager import SessionManager
from backend.integrations.social_media.registry import SocialConnectorRegistry
from backend.schemas.domain import (
    AgentFramework,
    CampaignCreate,
    ContentType,
    IdentityProfileCreate,
    LifecycleStatus,
    MatchClassification,
    PIICategory,
    PlatformSlug,
    RemovalStrategy,
)
from backend.security.encryption import TokenEncryptor
from backend.security.vault import CredentialProvider
from backend.services.classification_service import (
    assess_sensitivity_risk,
    match_user_identity,
)
from backend.services.rag_service import RAGPolicyService
from backend.tools.gateway import ToolGateway
from knowledge_base.ingestion.ingest import load_knowledge_base_documents
from knowledge_base.ingestion.verify_freshness import audit_knowledge_base_freshness


def test_knowledge_base_loaded_in_priority_order_with_metadata():
    docs = load_knowledge_base_documents()
    platforms_seen = [d.platform for d in docs]
    assert platforms_seen[0] == "twitter"
    assert "instagram" in platforms_seen
    assert "facebook" in platforms_seen
    assert "reddit" in platforms_seen
    assert platforms_seen.index("twitter") < platforms_seen.index("instagram")
    assert platforms_seen.index("instagram") < platforms_seen.index("facebook")
    assert platforms_seen.index("facebook") < platforms_seen.index("reddit")

    for doc in docs:
        assert doc.source_url.startswith("http")
        assert doc.document_version
        assert doc.content_hash


def test_freshness_audit_flags_stale_documents():
    future = datetime.now(UTC) + timedelta(days=365)
    report = audit_knowledge_base_freshness(max_age_days=90, now=future)
    assert len(report) >= 5
    assert all(entry["is_stale"] is True for entry in report)


def test_rag_prefers_official_docs_and_attaches_citations_to_plan():
    rag = RAGPolicyService()
    twitter_hits = rag.retrieve_platform_policy(
        platform=PlatformSlug.TWITTER, query="delete tweet", top_k=2
    )
    assert len(twitter_hits) >= 1
    assert twitter_hits[0].is_official is True
    assert "x.com" in twitter_hits[0].source_url

    repo = InMemoryRepository()
    enc = TokenEncryptor(Fernet.generate_key().decode("utf-8"))
    registry = SocialConnectorRegistry()
    registry.register(
        BrowserSessionConnector(
            selectors=INSTAGRAM_SELECTORS,
            credential_provider=CredentialProvider(repo=repo, encryptor=enc),
            session_manager=SessionManager(repo=repo),
        )
    )
    gateway = ToolGateway(repo=repo, connectors=registry, rag_service=rag)
    user_id = uuid4()
    campaign = repo.create_campaign(
        user_id,
        CampaignCreate(
            title="IG RAG Plan",
            target_platforms=[PlatformSlug.INSTAGRAM],
            is_simulation=False,
            live_platforms=[PlatformSlug.INSTAGRAM],
        ),
        AgentFramework.GOOGLE_ADK,
    )
    ig_platform = repo.get_platform_by_slug(PlatformSlug.INSTAGRAM)
    assert ig_platform is not None
    vault = repo.upsert_session_vault(
        user_id=user_id,
        platform_slug=PlatformSlug.INSTAGRAM,
        encrypted_session_state=enc.encrypt('{"cookies": [], "origins": []}'),
    )
    fp = repo.create_or_update_footprint(
        user_id=user_id,
        campaign_id=campaign.id,
        platform_id=ig_platform.id,
        vault_id=vault.id,
        external_item_id="ig-media-1",
        content_type=ContentType.MEDIA,
        source_url="https://www.instagram.com/p/ig-media-1/",
        content_hash="hash1",
        redacted_preview="Photo",
        pii_categories=[],
        match_classification=MatchClassification.CONFIRMED_MATCH,
        confidence_score=0.98,
        removal_strategy=RemovalStrategy.UNSUPPORTED,
    )
    planned = gateway.create_removal_plan_for_footprint(
        user_id=user_id,
        campaign_id=campaign.id,
        footprint_id=fp.id,
        platform_slug=PlatformSlug.INSTAGRAM,
    )
    assert planned.removal_strategy == RemovalStrategy.BROWSER_SESSION
    assert planned.status == LifecycleStatus.PLANNED
    citations = planned.planned_actions[0]["policy_citations"]
    assert len(citations) >= 1
    assert citations[0]["is_official"] is True


def test_classification_sensitivity_risk_and_email_hash_match():
    assert assess_sensitivity_risk([PIICategory.PERSONAL_ID]) == "high"
    assert assess_sensitivity_risk([PIICategory.CONTACT, PIICategory.LOCATION]) == "high"
    assert assess_sensitivity_risk([PIICategory.MEDIA]) == "medium"
    assert assess_sensitivity_risk([PIICategory.PUBLIC_CONTENT]) == "low"

    repo = InMemoryRepository()
    user_id = uuid4()
    platform = repo.get_platform_by_slug(PlatformSlug.TWITTER)
    assert platform is not None
    profile = repo.create_identity_profile(
        user_id,
        IdentityProfileCreate(
            profile_label="Primary",
            full_name="Alex Rivera",
            known_usernames=["alex_dev"],
            emails=["alex@example.com"],
        ),
    )
    item = DiscoveredItem(
        external_item_id="tw-email-match",
        content_type=ContentType.POST,
        source_url="https://x.com/alex_dev/status/99",
        text_content="Contact me at alex@example.com",
        author_handle="alex_dev",
    )
    cls, score, signals = match_user_identity(
        item=item,
        identity_profiles=[profile],
        vault_accounts=[],
        platform_id=platform.id,
    )
    assert cls == MatchClassification.CONFIRMED_MATCH
    assert score >= 0.90
    assert "email_hash_match" in signals

"""Canonical Tool Gateway registry shared by Google ADK and Azure AI Foundry adapters."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolContract:
    name: str
    domain: str
    description: str
    requires_consent: bool = False


TOOL_CONTRACTS: tuple[ToolContract, ...] = (
    # Discovery
    ToolContract("search_social_profile", "discovery", "Search candidate profiles on a supported platform."),
    ToolContract("discover_public_content", "discovery", "Discover accessible posts, comments, or bio fields via authenticated browser session."),
    ToolContract("retrieve_profile_metadata", "discovery", "Retrieve structured metadata for a candidate profile."),
    ToolContract("collect_footprint_evidence", "discovery", "Persist sanitized evidence artifacts for a footprint."),
    # Classification
    ToolContract("classify_personal_information", "classification", "Categorize PII and sensitivity of discovered content."),
    ToolContract("match_user_identity", "classification", "Score identity match against user identity profiles."),
    ToolContract("detect_duplicate_footprints", "classification", "Cluster duplicate URLs or content hashes."),
    # Planning
    ToolContract("retrieve_platform_policy", "planning", "Retrieve official platform policy chunks via pgvector RAG."),
    ToolContract("check_platform_capabilities", "planning", "Inspect deterministic platform browser-session capabilities."),
    ToolContract("create_removal_plan", "planning", "Persist platform-specific 3-step UI deletion or guided action plan."),
    ToolContract("validate_action_permissions", "planning", "Check vault login status, ownership, budgets, and consent status."),
    # Execution
    ToolContract("execute_supported_content_removal", "execution", "Delete user-owned content via 3-step confirmed UI transaction.", requires_consent=True),
    ToolContract("initiate_authorized_account_deletion", "execution", "Initiate explicit confirmed account deletion.", requires_consent=True),
    ToolContract("destroy_platform_session", "execution", "Destroy browser session profile directory and delete vault login.", requires_consent=True),
    ToolContract("check_removal_request_status", "execution", "Check status of a deletion request."),
    # Verification
    ToolContract("check_public_content_accessibility", "verification", "Re-fetch public URL without auth; detect 404 vs login wall."),
    ToolContract("verify_removal_status", "verification", "Dual-view verification combining authenticated view and public re-fetch."),
    ToolContract("record_verification_result", "verification", "Record immutable verification evidence and outcome."),
    ToolContract("schedule_verification", "verification", "Schedule follow-up verification check in verification_worker."),
    # Workflow
    ToolContract("create_campaign", "workflow", "Create a new discovery/erasure campaign."),
    ToolContract("create_agent_task", "workflow", "Record an agent execution task and telemetry."),
    ToolContract("update_campaign_status", "workflow", "Transition campaign lifecycle state."),
    ToolContract("record_audit_event", "workflow", "Record an immutable audit log event."),
    ToolContract("generate_campaign_report", "workflow", "Consolidate final campaign report."),
)

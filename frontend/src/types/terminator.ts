export type AgentFramework = "google_adk" | "azure_foundry";

/** Counts returned by the campaign report endpoint. */
export interface CampaignCounts {
  total_footprints?: number;
  confirmed_matches?: number;
  possible_matches?: number;
  deletion_requests?: number;
  confirmed_removed?: number;
  confirmed_removals?: number;
  verified_removed?: number;
  unverified?: number;
  publicly_inaccessible?: number;
  inconclusive?: number;
  failed_skipped?: number;
  blocked_platforms?: number;
  needs_user_action?: number;
  [key: string]: number | undefined;
}

export type PlatformSlug = "twitter" | "instagram" | "facebook" | "reddit";

export type LifecycleStatus =
  | "DISCOVERED"
  | "CLASSIFIED"
  | "PLANNED"
  | "AUTHORIZED"
  | "SUBMITTED"
  | "ACKNOWLEDGED"
  | "IN_PROGRESS"
  | "PARTIALLY_COMPLETED"
  | "VERIFIED"
  | "REJECTED"
  | "FAILED"
  | "INCONCLUSIVE"
  | "EXEMPTED"
  | "CANCELLED"
  | "NEEDS_USER_ACTION"
  | "BLOCKED_BY_PLATFORM";

export type MatchClassification =
  | "confirmed_match"
  | "possible_match"
  | "false_positive"
  | "requires_user_review";

export interface SocialPlatform {
  id: string;
  slug: PlatformSlug;
  display_name: string;
  priority_order: number;
  category: string;
  capabilities_json: {
    access_mode?: string;
    operations?: Record<string, string>;
    session_max_actions?: number;
    notes?: string;
  };
  is_enabled: boolean;
}

export const VaultErrorCode = {
  INTERACTIVE_BROWSER_UNAVAILABLE: "interactive_browser_unavailable",
} as const;

export type VaultErrorCodeValue = (typeof VaultErrorCode)[keyof typeof VaultErrorCode];

export interface HealthResponse {
  status: string;
  service: string;
  agent_framework: string;
  environment: string;
  interactive_browser_available: boolean;
}

export type ConnectSessionStatus =
  | "awaiting_login"
  | "challenge_detected"
  | "completed"
  | "failed"
  | "expired";

export interface ConnectSessionStart {
  flow_id: string;
  platform: PlatformSlug;
  login_url: string;
  status: ConnectSessionStatus;
  expires_at: string;
  detail?: string;
}

export interface ConnectSessionPoll {
  flow_id: string;
  platform: PlatformSlug;
  status: ConnectSessionStatus;
  login_url: string;
  expires_at: string;
  detail: string;
  account_label?: string | null;
  session_expires_at?: string | null;
  vault_status?: VaultAccountStatus | null;
}

export interface SessionExportInstructions {
  platform: PlatformSlug;
  display_name: string;
  required_cookies: string[];
  allowed_domains: string[];
  steps: string[];
}

export interface ExtensionConnectCodeResponse {
  code: string;
  platform: PlatformSlug;
  expires_at: string;
}

export interface BlockedAccountInfo {
  platform: PlatformSlug;
  status: string;
  block_type: string;
  detected_at?: string | null;
  cooldown_until?: string | null;
  consecutive_blocks: number;
  resume_note: string;
}

export interface FailedItemInfo {
  request_id: string;
  footprint_id?: string | null;
  error_code?: string | null;
  reason?: string | null;
}

export interface VaultAccountStatus {
  id: string;
  user_id: string;
  platform_id: string;
  platform_slug: PlatformSlug;
  status: string;
  daily_actions_count: number;
  session_expires_at?: string | null;
  last_verified_at?: string;
  connection_state?: string | null;
  error_code?: string | null;
  created_at: string;
}

export interface BrowserSessionStatus {
  id: string;
  user_id: string;
  platform_id: string;
  platform_slug?: PlatformSlug;
  profile_dir_name: string;
  session_status: string;
  challenge_reason?: string;
  challenge_url?: string;
  detected_at?: string | null;
  block_type?: string | null;
  cooldown_until?: string | null;
  consecutive_blocks: number;
  actions_executed_count: number;
  expires_at: string;
  last_authenticated_at?: string;
}

export interface IdentityProfile {
  id: string;
  user_id: string;
  profile_label: string;
  full_name?: string;
  known_usernames: string[];
  known_profile_urls: string[];
  email_hashes: string[];
  location_hints: string[];
  bio_keywords: string[];
  is_primary: boolean;
  created_at: string;
}

export interface Campaign {
  id: string;
  user_id: string;
  title: string;
  target_platforms: string[];
  status: LifecycleStatus;
  active_framework: AgentFramework;
  is_simulation: boolean;
  summary_stats: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface Footprint {
  id: string;
  campaign_id: string;
  platform_id: string;
  content_type: string;
  source_url: string;
  redacted_preview?: string;
  pii_categories: string[];
  match_classification: MatchClassification;
  confidence_score: number;
  removal_strategy: string;
  status: LifecycleStatus;
  discovered_at: string;
}

export type MessageRole = "user" | "agent" | "system";

export type MessageType =
  | "agent_question"
  | "user_answer"
  | "secure_entry_link"
  | "discovered_item_card"
  | "challenge_card"
  | "approval_card"
  | "progress_update"
  | "result";

export interface CampaignMessage {
  id: string;
  user_id: string;
  campaign_id: string;
  role: MessageRole;
  message_type: MessageType;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface ApprovalItem {
  footprint_id: string;
  platform: PlatformSlug;
  redacted_preview: string;
  strategy: string;
  execution_mode?: "live" | "simulated" | "needs_setup";
  confidence_score: number;
}

export interface FrameworkBenchmarkMetrics {
  framework: AgentFramework;
  orchestrator: string;
  model_or_deployment: string;
  tool_adapter: string;
  specialist_wrapper: string;
  telemetry_hook: string;
  status: string;
  latency_ms: number;
  input_tokens: number;
  output_tokens: number;
  agent_tasks_logged: number;
  unique_agents_observed: number;
  confirmed_removals: number;
  false_deletion_claims: number;
  summary: string;
}

export interface FrameworkComparisonReport {
  simulated?: boolean;
  execution_architecture?: string;
  sdk_independent_execution?: boolean;
  comparison_mode?: string;
  comparison_note?: string;
  active_framework: AgentFramework;
  campaign_execution?: {
    active_framework: AgentFramework;
    orchestrator: string;
    model_name: string;
    telemetry_hook: string;
    stages_recorded: number;
    total_latency_ms: number;
    total_tool_calls: number;
    stage_names: string[];
  } | null;
  comparison: {
    google_adk: FrameworkBenchmarkMetrics;
    azure_foundry: FrameworkBenchmarkMetrics;
  };
  shared_invariants: string[];
}

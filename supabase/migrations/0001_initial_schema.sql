-- Terminator Schema (Browser-Session Access Layer & Credential Vault)
CREATE EXTENSION IF NOT EXISTS "pgcrypto";
CREATE EXTENSION IF NOT EXISTS "vector";

CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = timezone('utc', now());
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- 1. users (mirrors auth.users)
CREATE TABLE IF NOT EXISTS public.users (
    id uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    email text NOT NULL UNIQUE,
    display_name text,
    data_retention_days integer NOT NULL DEFAULT 90 CHECK (data_retention_days BETWEEN 7 AND 3650),
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

DROP TRIGGER IF EXISTS trg_users_updated_at ON public.users;
CREATE TRIGGER trg_users_updated_at
    BEFORE UPDATE ON public.users
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE OR REPLACE FUNCTION public.handle_new_auth_user()
RETURNS TRIGGER AS $$
BEGIN
    INSERT INTO public.users (id, email, display_name)
    VALUES (
        NEW.id,
        NEW.email,
        COALESCE(NEW.raw_user_meta_data->>'display_name', split_part(NEW.email, '@', 1))
    )
    ON CONFLICT (id) DO NOTHING;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

DROP TRIGGER IF EXISTS on_auth_user_created ON auth.users;
CREATE TRIGGER on_auth_user_created
    AFTER INSERT ON auth.users
    FOR EACH ROW EXECUTE FUNCTION public.handle_new_auth_user();

-- 2. social_platforms
CREATE TABLE IF NOT EXISTS public.social_platforms (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug text NOT NULL UNIQUE,
    display_name text NOT NULL,
    priority_order integer NOT NULL,
    category text NOT NULL DEFAULT 'social_media',
    capabilities_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_enabled boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_social_platforms_priority
    ON public.social_platforms (priority_order ASC);

-- 3. identity_profiles
CREATE TABLE IF NOT EXISTS public.identity_profiles (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    profile_label text NOT NULL DEFAULT 'Primary Identity',
    full_name text,
    known_usernames text[] NOT NULL DEFAULT '{}',
    known_profile_urls text[] NOT NULL DEFAULT '{}',
    email_hashes text[] NOT NULL DEFAULT '{}',
    location_hints text[] NOT NULL DEFAULT '{}',
    bio_keywords text[] NOT NULL DEFAULT '{}',
    is_primary boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_identity_profiles_user_id
    ON public.identity_profiles (user_id);

DROP TRIGGER IF EXISTS trg_identity_profiles_updated_at ON public.identity_profiles;
CREATE TRIGGER trg_identity_profiles_updated_at
    BEFORE UPDATE ON public.identity_profiles
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- 4. credential_vault (Fernet-encrypted Playwright storageState only; NO passwords/TOTP ever; service_role only)
CREATE TABLE IF NOT EXISTS public.credential_vault (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    platform_id uuid NOT NULL REFERENCES public.social_platforms(id) ON DELETE RESTRICT,
    encrypted_session_state text NOT NULL,
    session_expires_at timestamptz,
    key_version text NOT NULL DEFAULT 'v1',
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired', 'blocked', 'disabled')),
    daily_actions_count integer NOT NULL DEFAULT 0,
    daily_actions_reset_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    last_verified_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    CONSTRAINT uq_credential_vault_user_platform UNIQUE (user_id, platform_id)
);

CREATE INDEX IF NOT EXISTS idx_credential_vault_user_platform
    ON public.credential_vault (user_id, platform_id);

DROP TRIGGER IF EXISTS trg_credential_vault_updated_at ON public.credential_vault;
CREATE TRIGGER trg_credential_vault_updated_at
    BEFORE UPDATE ON public.credential_vault
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- 4b. browser_sessions (per-user, per-platform tmpfs 0700 session state & block cooldown state; service_role only)
CREATE TABLE IF NOT EXISTS public.browser_sessions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    platform_id uuid NOT NULL REFERENCES public.social_platforms(id) ON DELETE RESTRICT,
    profile_dir_name text NOT NULL,
    session_status text NOT NULL DEFAULT 'expired' CHECK (
        session_status IN ('active', 'blocked', 'needs_user', 'expired', 'destroyed')
    ),
    challenge_reason text,
    challenge_url text,
    detected_at timestamptz,
    block_type text,
    cooldown_until timestamptz,
    consecutive_blocks integer NOT NULL DEFAULT 0,
    actions_executed_count integer NOT NULL DEFAULT 0,
    expires_at timestamptz NOT NULL,
    last_authenticated_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    CONSTRAINT uq_browser_session_user_platform UNIQUE (user_id, platform_id)
);

DROP TRIGGER IF EXISTS trg_browser_sessions_updated_at ON public.browser_sessions;
CREATE TRIGGER trg_browser_sessions_updated_at
    BEFORE UPDATE ON public.browser_sessions
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- 5. erasure_campaigns
CREATE TABLE IF NOT EXISTS public.erasure_campaigns (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    title text NOT NULL,
    target_platforms text[] NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'DISCOVERED' CHECK (status IN (
        'DISCOVERED', 'CLASSIFIED', 'PLANNED', 'AUTHORIZED', 'SUBMITTED',
        'ACKNOWLEDGED', 'IN_PROGRESS', 'PARTIALLY_COMPLETED', 'VERIFIED',
        'REJECTED', 'FAILED', 'INCONCLUSIVE', 'EXEMPTED', 'CANCELLED',
        'NEEDS_USER_ACTION', 'BLOCKED_BY_PLATFORM'
    )),
    active_framework text NOT NULL DEFAULT 'google_adk' CHECK (active_framework IN ('google_adk', 'azure_foundry')),
    is_simulation boolean NOT NULL DEFAULT false,
    summary_stats jsonb NOT NULL DEFAULT '{}'::jsonb,
    started_at timestamptz,
    completed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_campaigns_user_status
    ON public.erasure_campaigns (user_id, status, created_at DESC);

DROP TRIGGER IF EXISTS trg_erasure_campaigns_updated_at ON public.erasure_campaigns;
CREATE TRIGGER trg_erasure_campaigns_updated_at
    BEFORE UPDATE ON public.erasure_campaigns
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- 6. footprints
CREATE TABLE IF NOT EXISTS public.footprints (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid NOT NULL REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    platform_id uuid NOT NULL REFERENCES public.social_platforms(id) ON DELETE RESTRICT,
    vault_id uuid REFERENCES public.credential_vault(id) ON DELETE SET NULL,
    duplicate_of_id uuid REFERENCES public.footprints(id) ON DELETE SET NULL,
    external_item_id text,
    content_type text NOT NULL CHECK (content_type IN ('profile', 'post', 'comment', 'media', 'bio_field')),
    source_url text NOT NULL,
    content_hash text,
    redacted_preview text,
    pii_categories text[] NOT NULL DEFAULT '{}',
    match_classification text NOT NULL DEFAULT 'requires_user_review' CHECK (
        match_classification IN ('confirmed_match', 'possible_match', 'false_positive', 'requires_user_review')
    ),
    confidence_score numeric(4,3) NOT NULL DEFAULT 0.000 CHECK (confidence_score >= 0.000 AND confidence_score <= 1.000),
    removal_strategy text NOT NULL DEFAULT 'browser_session' CHECK (
        removal_strategy IN ('browser_session', 'guided_user_action', 'unsupported', 'exempted', 'simulated')
    ),
    planned_actions jsonb NOT NULL DEFAULT '[]'::jsonb,
    status text NOT NULL DEFAULT 'DISCOVERED' CHECK (status IN (
        'DISCOVERED', 'CLASSIFIED', 'PLANNED', 'AUTHORIZED', 'SUBMITTED',
        'ACKNOWLEDGED', 'IN_PROGRESS', 'PARTIALLY_COMPLETED', 'VERIFIED',
        'REJECTED', 'FAILED', 'INCONCLUSIVE', 'EXEMPTED', 'CANCELLED',
        'NEEDS_USER_ACTION', 'BLOCKED_BY_PLATFORM'
    )),
    discovered_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_footprint_campaign_platform_ext
    ON public.footprints (campaign_id, platform_id, external_item_id)
    WHERE external_item_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_footprints_campaign_status
    ON public.footprints (campaign_id, status);

CREATE INDEX IF NOT EXISTS idx_footprints_user_match
    ON public.footprints (user_id, match_classification);

DROP TRIGGER IF EXISTS trg_footprints_updated_at ON public.footprints;
CREATE TRIGGER trg_footprints_updated_at
    BEFORE UPDATE ON public.footprints
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- 7. footprint_evidence
CREATE TABLE IF NOT EXISTS public.footprint_evidence (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    footprint_id uuid NOT NULL REFERENCES public.footprints(id) ON DELETE CASCADE,
    evidence_type text NOT NULL CHECK (evidence_type IN ('browser_metadata', 'url_snapshot', 'identity_signal', 'storage_artifact')),
    storage_path text,
    evidence_payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    sha256_digest text NOT NULL,
    collected_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_evidence_footprint
    ON public.footprint_evidence (footprint_id);

-- 8. consents
CREATE TABLE IF NOT EXISTS public.consents (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    vault_id uuid REFERENCES public.credential_vault(id) ON DELETE SET NULL,
    action_type text NOT NULL CHECK (action_type IN ('vault_credential', 'discovery', 'content_removal', 'account_deletion')),
    target_scope jsonb NOT NULL DEFAULT '{}'::jsonb,
    consent_text_version text NOT NULL,
    confirmation_phrase_verified boolean NOT NULL DEFAULT false,
    granted_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    expires_at timestamptz,
    revoked_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_consents_user_campaign_action
    ON public.consents (user_id, campaign_id, action_type);

-- 9. deletion_requests
CREATE TABLE IF NOT EXISTS public.deletion_requests (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid NOT NULL REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    footprint_id uuid REFERENCES public.footprints(id) ON DELETE CASCADE,
    consent_id uuid NOT NULL REFERENCES public.consents(id) ON DELETE RESTRICT,
    vault_id uuid REFERENCES public.credential_vault(id) ON DELETE SET NULL,
    execution_mode text NOT NULL CHECK (execution_mode IN ('browser_session', 'guided_user_action', 'simulated')),
    operation_type text NOT NULL CHECK (operation_type IN ('delete_post', 'delete_comment', 'delete_media', 'delete_account')),
    idempotency_key text NOT NULL UNIQUE,
    external_request_id text,
    status text NOT NULL DEFAULT 'AUTHORIZED' CHECK (status IN (
        'AUTHORIZED', 'SUBMITTED', 'ACKNOWLEDGED', 'IN_PROGRESS', 'PARTIALLY_COMPLETED',
        'VERIFIED', 'REJECTED', 'FAILED', 'INCONCLUSIVE', 'EXEMPTED', 'CANCELLED',
        'NEEDS_USER_ACTION', 'BLOCKED_BY_PLATFORM'
    )),
    retry_count integer NOT NULL DEFAULT 0,
    next_retry_at timestamptz,
    last_error_code text,
    last_error_message text,
    submitted_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_deletion_requests_status_retry
    ON public.deletion_requests (status, next_retry_at);

CREATE INDEX IF NOT EXISTS idx_deletion_requests_campaign
    ON public.deletion_requests (campaign_id);

DROP TRIGGER IF EXISTS trg_deletion_requests_updated_at ON public.deletion_requests;
CREATE TRIGGER trg_deletion_requests_updated_at
    BEFORE UPDATE ON public.deletion_requests
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- 10. request_events
CREATE TABLE IF NOT EXISTS public.request_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    deletion_request_id uuid NOT NULL REFERENCES public.deletion_requests(id) ON DELETE CASCADE,
    from_status text,
    to_status text NOT NULL,
    actor_type text NOT NULL CHECK (actor_type IN ('agent', 'worker', 'user', 'session_guard', 'backend_guard')),
    event_payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_request_events_request_time
    ON public.request_events (deletion_request_id, created_at ASC);

-- 11. verification_results
CREATE TABLE IF NOT EXISTS public.verification_results (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    footprint_id uuid NOT NULL REFERENCES public.footprints(id) ON DELETE CASCADE,
    deletion_request_id uuid REFERENCES public.deletion_requests(id) ON DELETE SET NULL,
    outcome text NOT NULL CHECK (outcome IN (
        'CONFIRMED_REMOVED', 'PUBLICLY_INACCESSIBLE', 'REQUEST_ACKNOWLEDGED',
        'PROCESSING', 'STILL_PUBLICLY_AVAILABLE', 'VISIBILITY_CHANGED',
        'INCONCLUSIVE', 'REJECTED', 'EXEMPTED', 'REQUIRES_USER_ACTION'
    )),
    check_method text NOT NULL CHECK (check_method IN ('authenticated_view', 'public_http', 'dual_view', 'user_attestation', 'simulated')),
    http_status integer,
    api_confirmed_absent boolean,
    evidence_storage_path text,
    notes text NOT NULL DEFAULT '',
    checked_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    next_check_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_verification_footprint_time
    ON public.verification_results (footprint_id, checked_at DESC);

CREATE INDEX IF NOT EXISTS idx_verification_next_check
    ON public.verification_results (next_check_at)
    WHERE next_check_at IS NOT NULL;

-- 12. agent_tasks
CREATE TABLE IF NOT EXISTS public.agent_tasks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid NOT NULL REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    framework text NOT NULL CHECK (framework IN ('google_adk', 'azure_foundry')),
    agent_name text NOT NULL CHECK (agent_name IN (
        'orchestrator', 'discovery', 'classification', 'privacy_planning', 'deletion_execution', 'verification'
    )),
    model_name text NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed', 'failed', 'retrying', 'partial')),
    input_tokens integer NOT NULL DEFAULT 0,
    output_tokens integer NOT NULL DEFAULT 0,
    latency_ms integer NOT NULL DEFAULT 0,
    tool_calls_summary jsonb NOT NULL DEFAULT '[]'::jsonb,
    error_message text,
    started_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    completed_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_agent_tasks_campaign_framework
    ON public.agent_tasks (campaign_id, framework, started_at ASC);

-- 13. audit_logs
CREATE TABLE IF NOT EXISTS public.audit_logs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid REFERENCES public.users(id) ON DELETE SET NULL,
    actor_type text NOT NULL CHECK (actor_type IN ('user', 'agent', 'backend_guard', 'worker', 'session_manager')),
    framework text,
    action text NOT NULL,
    resource_type text NOT NULL,
    resource_id uuid,
    decision text NOT NULL CHECK (decision IN ('allowed', 'denied', 'executed', 'error', 'aborted')),
    reason text NOT NULL DEFAULT '',
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_user_time
    ON public.audit_logs (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_logs_action_time
    ON public.audit_logs (action, created_at DESC);

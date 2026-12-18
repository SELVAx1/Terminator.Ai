-- Terminator Row Level Security (RLS) Policies (Core Schema & Vault Views)

ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.social_platforms ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.identity_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.credential_vault ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.browser_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.erasure_campaigns ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.footprints ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.footprint_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.consents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.deletion_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.request_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.verification_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_logs ENABLE ROW LEVEL SECURITY;

-- users
DROP POLICY IF EXISTS "users_select_own" ON public.users;
CREATE POLICY "users_select_own" ON public.users
    FOR SELECT USING (auth.uid() = id);
DROP POLICY IF EXISTS "users_update_own" ON public.users;
CREATE POLICY "users_update_own" ON public.users
    FOR UPDATE USING (auth.uid() = id) WITH CHECK (auth.uid() = id);

-- social_platforms (read-only catalog)
DROP POLICY IF EXISTS "social_platforms_select_authenticated" ON public.social_platforms;
CREATE POLICY "social_platforms_select_authenticated" ON public.social_platforms
    FOR SELECT TO authenticated USING (true);

-- identity_profiles
DROP POLICY IF EXISTS "identity_profiles_select_own" ON public.identity_profiles;
CREATE POLICY "identity_profiles_select_own" ON public.identity_profiles
    FOR SELECT USING (auth.uid() = user_id);
DROP POLICY IF EXISTS "identity_profiles_insert_own" ON public.identity_profiles;
CREATE POLICY "identity_profiles_insert_own" ON public.identity_profiles
    FOR INSERT WITH CHECK (auth.uid() = user_id);
DROP POLICY IF EXISTS "identity_profiles_update_own" ON public.identity_profiles;
CREATE POLICY "identity_profiles_update_own" ON public.identity_profiles
    FOR UPDATE USING (auth.uid() = user_id) WITH CHECK (auth.uid() = user_id);
DROP POLICY IF EXISTS "identity_profiles_delete_own" ON public.identity_profiles;
CREATE POLICY "identity_profiles_delete_own" ON public.identity_profiles
    FOR DELETE USING (auth.uid() = user_id);

-- credential_vault & browser_sessions: ZERO policies for anon/authenticated -> service_role only!

-- Metadata-only view exposing non-secret vault status to the owning user
CREATE OR REPLACE VIEW public.vault_account_status
WITH (security_invoker = false) AS
SELECT
    v.id,
    v.user_id,
    v.platform_id,
    p.slug AS platform_slug,
    v.status,
    v.daily_actions_count,
    v.session_expires_at,
    v.last_verified_at,
    v.created_at
FROM public.credential_vault v
JOIN public.social_platforms p ON p.id = v.platform_id
WHERE v.user_id = auth.uid();

GRANT SELECT ON public.vault_account_status TO authenticated;

-- erasure_campaigns
DROP POLICY IF EXISTS "campaigns_select_own" ON public.erasure_campaigns;
CREATE POLICY "campaigns_select_own" ON public.erasure_campaigns
    FOR SELECT USING (auth.uid() = user_id);
DROP POLICY IF EXISTS "campaigns_insert_own" ON public.erasure_campaigns;
CREATE POLICY "campaigns_insert_own" ON public.erasure_campaigns
    FOR INSERT WITH CHECK (auth.uid() = user_id);

-- footprints
DROP POLICY IF EXISTS "footprints_select_own" ON public.footprints;
CREATE POLICY "footprints_select_own" ON public.footprints
    FOR SELECT USING (auth.uid() = user_id);

-- footprint_evidence
DROP POLICY IF EXISTS "footprint_evidence_select_own" ON public.footprint_evidence;
CREATE POLICY "footprint_evidence_select_own" ON public.footprint_evidence
    FOR SELECT USING (auth.uid() = user_id);

-- consents
DROP POLICY IF EXISTS "consents_select_own" ON public.consents;
CREATE POLICY "consents_select_own" ON public.consents
    FOR SELECT USING (auth.uid() = user_id);
DROP POLICY IF EXISTS "consents_insert_own" ON public.consents;
CREATE POLICY "consents_insert_own" ON public.consents
    FOR INSERT WITH CHECK (auth.uid() = user_id);
DROP POLICY IF EXISTS "consents_update_own" ON public.consents;
CREATE POLICY "consents_update_own" ON public.consents
    FOR UPDATE USING (auth.uid() = user_id) WITH CHECK (auth.uid() = user_id);

-- deletion_requests
DROP POLICY IF EXISTS "deletion_requests_select_own" ON public.deletion_requests;
CREATE POLICY "deletion_requests_select_own" ON public.deletion_requests
    FOR SELECT USING (auth.uid() = user_id);

-- request_events
DROP POLICY IF EXISTS "request_events_select_own" ON public.request_events;
CREATE POLICY "request_events_select_own" ON public.request_events
    FOR SELECT USING (auth.uid() = user_id);

-- verification_results
DROP POLICY IF EXISTS "verification_results_select_own" ON public.verification_results;
CREATE POLICY "verification_results_select_own" ON public.verification_results
    FOR SELECT USING (auth.uid() = user_id);

-- agent_tasks
DROP POLICY IF EXISTS "agent_tasks_select_own" ON public.agent_tasks;
CREATE POLICY "agent_tasks_select_own" ON public.agent_tasks
    FOR SELECT USING (auth.uid() = user_id);

-- audit_logs
DROP POLICY IF EXISTS "audit_logs_select_own" ON public.audit_logs;
CREATE POLICY "audit_logs_select_own" ON public.audit_logs
    FOR SELECT USING (auth.uid() = user_id);

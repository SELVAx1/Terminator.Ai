-- 0009: Durable connect-session flow_state and cursor-replayable flow_events.
-- Note: The Python backend connects with Supabase service_role, which bypasses RLS.
-- flow_state is service_role-only. flow_events grants SELECT to authenticated users
-- strictly for their own rows (auth.uid() = user_id) in case a client ever reads directly.

-- 1. flow_state: persists guided connect-session state across restarts.
CREATE TABLE IF NOT EXISTS public.flow_state (
    flow_id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    platform_slug text NOT NULL,
    login_url text NOT NULL,
    profile_dir text NOT NULL DEFAULT '',
    consent_text_version text NOT NULL DEFAULT '2026-12-session-v1',
    campaign_id uuid REFERENCES public.erasure_campaigns(id) ON DELETE SET NULL,
    status text NOT NULL CHECK (status IN ('awaiting_login', 'challenge_detected', 'completed', 'failed', 'expired')),
    detail text NOT NULL DEFAULT '',
    account_label text,
    session_expires_at timestamptz,
    expiry_source text,
    vault_status_json jsonb,
    expires_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_flow_state_status_expires
    ON public.flow_state (status, expires_at);

ALTER TABLE public.flow_state ENABLE ROW LEVEL SECURITY;

-- 2. flow_events: monotonic cursor log for gap-free, bounded SSE replay (with retention pruning).
CREATE TABLE IF NOT EXISTS public.flow_events (
    id bigserial PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid NOT NULL REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    event_type text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_flow_events_campaign_cursor
    ON public.flow_events (user_id, campaign_id, id);

CREATE INDEX IF NOT EXISTS idx_flow_events_created_at
    ON public.flow_events (created_at);

ALTER TABLE public.flow_events ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "flow_events_select_own" ON public.flow_events;
CREATE POLICY "flow_events_select_own" ON public.flow_events
    FOR SELECT USING (auth.uid() = user_id);

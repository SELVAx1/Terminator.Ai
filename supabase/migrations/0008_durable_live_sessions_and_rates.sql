-- 0008: Durable live session heartbeats and race-free row-per-call rate limiting.
-- Note: The Python backend connects with Supabase service_role, which bypasses RLS.
-- These tables are internal runtime tables accessed exclusively via service_role;
-- RLS is enabled with no anon/authenticated policies so client keys cannot read or modify them.

-- 1. live_sessions: tracks which instance owns a live browser session and its heartbeat_at.
-- Reclaim ONLY rows where heartbeat_at < now() - interval '90 seconds' (never by instance_id != self).
CREATE TABLE IF NOT EXISTS public.live_sessions (
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    platform_slug text NOT NULL,
    instance_id text NOT NULL,
    profile_dir text NOT NULL,
    status text NOT NULL CHECK (status IN ('live', 'disconnected')),
    started_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    heartbeat_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    disconnected_at timestamptz,
    PRIMARY KEY (user_id, platform_slug)
);

CREATE INDEX IF NOT EXISTS idx_live_sessions_status_heartbeat
    ON public.live_sessions (status, heartbeat_at);

ALTER TABLE public.live_sessions ENABLE ROW LEVEL SECURITY;

-- 2. rate_limit_calls: row-per-call table (avoids array lost-update races).
CREATE TABLE IF NOT EXISTS public.rate_limit_calls (
    id bigserial PRIMARY KEY,
    user_id text NOT NULL,
    platform_slug text NOT NULL,
    called_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_rate_limit_calls_window
    ON public.rate_limit_calls (user_id, platform_slug, called_at DESC);

ALTER TABLE public.rate_limit_calls ENABLE ROW LEVEL SECURITY;

-- 3. rate_limit_cooldowns: monotonic cooldowns updated strictly via GREATEST().
CREATE TABLE IF NOT EXISTS public.rate_limit_cooldowns (
    user_id text NOT NULL,
    platform_slug text NOT NULL,
    cooldown_until timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    PRIMARY KEY (user_id, platform_slug)
);

ALTER TABLE public.rate_limit_cooldowns ENABLE ROW LEVEL SECURITY;

CREATE OR REPLACE FUNCTION public.set_rate_limit_cooldown(
    p_user_id text,
    p_platform_slug text,
    p_cooldown_until timestamptz
)
RETURNS timestamptz
LANGUAGE sql
SECURITY DEFINER
AS $$
    INSERT INTO public.rate_limit_cooldowns (user_id, platform_slug, cooldown_until, updated_at)
    VALUES (p_user_id, p_platform_slug, p_cooldown_until, timezone('utc', now()))
    ON CONFLICT (user_id, platform_slug) DO UPDATE
        SET cooldown_until = GREATEST(public.rate_limit_cooldowns.cooldown_until, EXCLUDED.cooldown_until),
            updated_at = timezone('utc', now())
    RETURNING cooldown_until;
$$;

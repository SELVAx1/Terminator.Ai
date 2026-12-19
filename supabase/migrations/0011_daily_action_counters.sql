-- Item 13: Per-account, per-day destructive action counters decoupled from browser_sessions
-- and credential_vault lifecycle so reconnect/expire/re-login never restore the daily budget.

CREATE TABLE IF NOT EXISTS public.daily_action_counters (
    user_id UUID NOT NULL,
    platform_slug TEXT NOT NULL,
    action_date DATE NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')::date,
    action_count INTEGER NOT NULL DEFAULT 0 CHECK (action_count >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, platform_slug, action_date)
);

ALTER TABLE public.daily_action_counters ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS daily_action_counters_select_own ON public.daily_action_counters;
CREATE POLICY daily_action_counters_select_own
    ON public.daily_action_counters
    FOR SELECT
    USING (auth.uid() = user_id);

-- Atomic conditional increment: returns new count if under cap, or -1 if cap reached.
CREATE OR REPLACE FUNCTION public.increment_daily_action_counter(
    p_user_id UUID,
    p_platform_slug TEXT,
    p_action_date DATE,
    p_cap INTEGER
)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_new_count INTEGER;
BEGIN
    INSERT INTO public.daily_action_counters (user_id, platform_slug, action_date, action_count, updated_at)
    VALUES (p_user_id, p_platform_slug, p_action_date, 1, now())
    ON CONFLICT (user_id, platform_slug, action_date) DO UPDATE
        SET action_count = public.daily_action_counters.action_count + 1,
            updated_at = now()
        WHERE public.daily_action_counters.action_count < p_cap
    RETURNING action_count INTO v_new_count;

    IF v_new_count IS NULL THEN
        RETURN -1;
    END IF;
    RETURN v_new_count;
END;
$$;

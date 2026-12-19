-- 0010: Durable execution_jobs table for non-blocking background removal execution.
-- Executor is currently an in-process asyncio task; table schema allows swapping to an external worker without migration.

CREATE TABLE IF NOT EXISTS public.execution_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid NOT NULL REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    consent_id uuid NOT NULL REFERENCES public.consents(id) ON DELETE RESTRICT,
    status text NOT NULL DEFAULT 'queued' CHECK (
        status IN ('queued', 'running', 'completed', 'partial', 'paused', 'failed')
    ),
    total_items integer NOT NULL DEFAULT 0,
    processed_items integer NOT NULL DEFAULT 0,
    attempt_count integer NOT NULL DEFAULT 0,
    last_error text,
    pause_reason text,
    footprint_ids uuid[] NOT NULL DEFAULT '{}',
    result_summary jsonb,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    updated_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_execution_jobs_user_campaign
    ON public.execution_jobs (user_id, campaign_id, created_at DESC);

ALTER TABLE public.execution_jobs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "execution_jobs_select_own" ON public.execution_jobs;
CREATE POLICY "execution_jobs_select_own" ON public.execution_jobs
    FOR SELECT USING (auth.uid() = user_id);

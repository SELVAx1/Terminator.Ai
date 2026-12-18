-- Terminator Incremental Migration: Conversational Threads, Approval Tokens & Constraint Alignment
-- Safe to run standalone on an existing DB (after 0001-0004) OR sequentially on a fresh DB.

-- 1. Ensure request_events accepts backend_guard actor_type (from ToolGateway)
ALTER TABLE public.request_events
    DROP CONSTRAINT IF EXISTS request_events_actor_type_check;
ALTER TABLE public.request_events
    ADD CONSTRAINT request_events_actor_type_check
    CHECK (actor_type IN ('agent', 'worker', 'user', 'session_guard', 'backend_guard'));

-- 2. Ensure agent_tasks accepts partial status (for halted NEEDS_USER / BLOCKED_BY_PLATFORM runs)
ALTER TABLE public.agent_tasks
    DROP CONSTRAINT IF EXISTS agent_tasks_status_check;
ALTER TABLE public.agent_tasks
    ADD CONSTRAINT agent_tasks_status_check
    CHECK (status IN ('queued', 'running', 'completed', 'failed', 'retrying', 'partial'));

-- 3. campaign_messages (one conversation thread per campaign)
CREATE TABLE IF NOT EXISTS public.campaign_messages (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid NOT NULL REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('agent', 'user', 'system')),
    message_type text NOT NULL CHECK (message_type IN (
        'agent_question', 'user_answer', 'secure_entry_link',
        'discovered_item_card', 'challenge_card', 'approval_card',
        'progress_update', 'result'
    )),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_campaign_messages_thread
    ON public.campaign_messages (campaign_id, created_at ASC);

-- 4. approval_tokens (single-use confirm_token bound strictly to exact footprint_ids)
CREATE TABLE IF NOT EXISTS public.approval_tokens (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    campaign_id uuid NOT NULL REFERENCES public.erasure_campaigns(id) ON DELETE CASCADE,
    confirm_token_hash text NOT NULL UNIQUE,
    footprint_ids uuid[] NOT NULL DEFAULT '{}',
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_approval_tokens_campaign
    ON public.approval_tokens (campaign_id, created_at DESC);

-- 5. Row Level Security for conversational tables
ALTER TABLE public.campaign_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.approval_tokens ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "campaign_messages_select_own" ON public.campaign_messages;
CREATE POLICY "campaign_messages_select_own" ON public.campaign_messages
    FOR SELECT USING (auth.uid() = user_id);

DROP POLICY IF EXISTS "campaign_messages_insert_own" ON public.campaign_messages;
CREATE POLICY "campaign_messages_insert_own" ON public.campaign_messages
    FOR INSERT WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS "approval_tokens_select_own" ON public.approval_tokens;
CREATE POLICY "approval_tokens_select_own" ON public.approval_tokens
    FOR SELECT USING (auth.uid() = user_id);

-- 6. Backfill public.users for any auth.users created before 0001_initial_schema.sql ran
INSERT INTO public.users (id, email, display_name)
SELECT
    au.id,
    COALESCE(au.email, au.id::text || '@users.local'),
    COALESCE(au.raw_user_meta_data->>'display_name', split_part(COALESCE(au.email, ''), '@', 1))
FROM auth.users au
ON CONFLICT (id) DO NOTHING;

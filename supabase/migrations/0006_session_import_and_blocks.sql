-- Terminator Incremental Migration: Session-Import Vault & Escalating Block State Machine

-- 1. Replace password credential columns on credential_vault with Fernet-encrypted storageState
ALTER TABLE public.credential_vault
    DROP COLUMN IF EXISTS encrypted_username,
    DROP COLUMN IF EXISTS encrypted_password,
    ADD COLUMN IF NOT EXISTS encrypted_session_state text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS session_expires_at timestamptz;

ALTER TABLE public.credential_vault
    DROP CONSTRAINT IF EXISTS credential_vault_status_check;
ALTER TABLE public.credential_vault
    ADD CONSTRAINT credential_vault_status_check
    CHECK (status IN ('active', 'expired', 'blocked', 'disabled'));

-- 2. Update browser_sessions status & block cooldown columns
ALTER TABLE public.browser_sessions
    ADD COLUMN IF NOT EXISTS detected_at timestamptz,
    ADD COLUMN IF NOT EXISTS block_type text,
    ADD COLUMN IF NOT EXISTS cooldown_until timestamptz,
    ADD COLUMN IF NOT EXISTS consecutive_blocks integer NOT NULL DEFAULT 0;

UPDATE public.browser_sessions
SET session_status = CASE
    WHEN session_status = 'logged_in' THEN 'active'
    WHEN session_status = 'blocked_by_platform' THEN 'blocked'
    WHEN session_status = 'failed' THEN 'expired'
    ELSE session_status
END
WHERE session_status IN ('logged_in', 'blocked_by_platform', 'failed');

ALTER TABLE public.browser_sessions
    DROP CONSTRAINT IF EXISTS browser_sessions_session_status_check;
ALTER TABLE public.browser_sessions
    ADD CONSTRAINT browser_sessions_session_status_check
    CHECK (session_status IN ('active', 'blocked', 'needs_user', 'expired', 'destroyed'));

-- 3. Default new erasure_campaigns to safe simulation mode (live off by default)
ALTER TABLE public.erasure_campaigns
    ALTER COLUMN is_simulation SET DEFAULT true;

-- 4. Update metadata-only vault status view (drop first because column order changed)
DROP VIEW IF EXISTS public.vault_account_status;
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

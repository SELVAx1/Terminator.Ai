-- Chrome MV3 extension single-use connect codes (5-minute TTL, hashed at rest).

CREATE TABLE IF NOT EXISTS public.extension_connect_codes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code_hash TEXT NOT NULL UNIQUE,
    user_id UUID NOT NULL,
    platform_slug TEXT NOT NULL,
    consent_text_version TEXT NOT NULL DEFAULT '2026-12-session-v1',
    campaign_id UUID,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_extension_connect_codes_user_platform
    ON public.extension_connect_codes (user_id, platform_slug);

ALTER TABLE public.extension_connect_codes ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS extension_connect_codes_select_own ON public.extension_connect_codes;
CREATE POLICY extension_connect_codes_select_own
    ON public.extension_connect_codes
    FOR SELECT
    USING (auth.uid() = user_id);

-- Atomic single-use redemption returning explicit outcome reason for wrong-platform,
-- expired, or reused codes without leaking another user's metadata.
CREATE OR REPLACE FUNCTION public.consume_extension_connect_code(
    p_code_hash TEXT,
    p_platform_slug TEXT
)
RETURNS TABLE (
    outcome TEXT,
    user_id UUID,
    campaign_id UUID,
    consent_text_version TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_row public.extension_connect_codes;
BEGIN
    SELECT * INTO v_row
    FROM public.extension_connect_codes
    WHERE code_hash = p_code_hash
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found'::TEXT, NULL::UUID, NULL::UUID, NULL::TEXT;
        RETURN;
    END IF;

    IF v_row.consumed_at IS NOT NULL THEN
        RETURN QUERY SELECT 'already_used'::TEXT, NULL::UUID, NULL::UUID, NULL::TEXT;
        RETURN;
    END IF;

    IF v_row.expires_at <= now() THEN
        RETURN QUERY SELECT 'expired'::TEXT, NULL::UUID, NULL::UUID, NULL::TEXT;
        RETURN;
    END IF;

    IF v_row.platform_slug <> p_platform_slug THEN
        RETURN QUERY SELECT 'wrong_platform'::TEXT, NULL::UUID, NULL::UUID, NULL::TEXT;
        RETURN;
    END IF;

    UPDATE public.extension_connect_codes
    SET consumed_at = now()
    WHERE id = v_row.id
      AND consumed_at IS NULL;

    RETURN QUERY SELECT 'ok'::TEXT, v_row.user_id, v_row.campaign_id, v_row.consent_text_version;
END;
$$;

-- 0007: Enforce DB-level approval_card_id binding, action binding, and atomic single-use consumption.

-- 1. Bind approval_tokens to an explicit action_type and record atomic consumption timestamp.
ALTER TABLE public.approval_tokens
    ADD COLUMN IF NOT EXISTS action_type text NOT NULL DEFAULT 'content_removal';

ALTER TABLE public.approval_tokens
    ADD COLUMN IF NOT EXISTS consumed_at timestamptz;

UPDATE public.approval_tokens
SET consumed_at = used_at
WHERE consumed_at IS NULL AND used_at IS NOT NULL;

-- 2. Bind consents to a real approval_tokens row with a DB-enforced single-use unique index.
ALTER TABLE public.consents
    ADD COLUMN IF NOT EXISTS approval_card_id uuid REFERENCES public.approval_tokens(id) ON DELETE RESTRICT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_consents_approval_card_id
    ON public.consents (approval_card_id)
    WHERE approval_card_id IS NOT NULL;

-- 3. Atomic single-statement consume + consent insert in one transaction.
-- Rolls back both if either the UPDATE matches 0 rows or the INSERT fails.
CREATE OR REPLACE FUNCTION public.consume_approval_and_grant_consent(
    p_user_id uuid,
    p_campaign_id uuid,
    p_action_type text,
    p_footprint_ids uuid[],
    p_approval_card_id uuid DEFAULT NULL,
    p_confirm_token_hash text DEFAULT NULL,
    p_consent_text_version text DEFAULT '2026-12-v1',
    p_expires_at timestamptz DEFAULT (timezone('utc', now()) + interval '24 hours')
)
RETURNS public.consents
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_token_id uuid;
    v_requested_sorted uuid[];
    v_consent public.consents;
BEGIN
    SELECT COALESCE(array_agg(DISTINCT x ORDER BY x), '{}'::uuid[])
    INTO v_requested_sorted
    FROM unnest(COALESCE(p_footprint_ids, '{}'::uuid[])) AS x;

    IF array_length(v_requested_sorted, 1) IS NULL THEN
        RETURN NULL;
    END IF;

    UPDATE public.approval_tokens
    SET consumed_at = timezone('utc', now()),
        used_at = timezone('utc', now())
    WHERE consumed_at IS NULL
      AND used_at IS NULL
      AND user_id = p_user_id
      AND campaign_id = p_campaign_id
      AND action_type = p_action_type
      AND expires_at > timezone('utc', now())
      AND (
          (p_approval_card_id IS NOT NULL AND id = p_approval_card_id)
          OR (p_confirm_token_hash IS NOT NULL AND confirm_token_hash = p_confirm_token_hash)
      )
      AND (
          SELECT COALESCE(array_agg(DISTINCT y ORDER BY y), '{}'::uuid[])
          FROM unnest(footprint_ids) AS y
      ) = v_requested_sorted
    RETURNING id INTO v_token_id;

    IF v_token_id IS NULL THEN
        RETURN NULL;
    END IF;

    INSERT INTO public.consents (
        user_id,
        campaign_id,
        action_type,
        approval_card_id,
        target_scope,
        consent_text_version,
        confirmation_phrase_verified,
        granted_at,
        expires_at
    )
    VALUES (
        p_user_id,
        p_campaign_id,
        p_action_type,
        v_token_id,
        jsonb_build_object('footprint_ids', to_jsonb(v_requested_sorted)),
        p_consent_text_version,
        false,
        timezone('utc', now()),
        p_expires_at
    )
    RETURNING * INTO v_consent;

    RETURN v_consent;
END;
$$;

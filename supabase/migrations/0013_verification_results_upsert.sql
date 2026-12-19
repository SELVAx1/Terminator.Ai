-- Item 24: One verification_results row per footprint_id updated in place with
-- attempts counter and last_verified_at. Historical rows are folded into
-- verification_history JSONB before enforcing the unique index so audit history survives.

ALTER TABLE public.verification_results
    ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    ADD COLUMN IF NOT EXISTS last_verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS verification_history JSONB NOT NULL DEFAULT '[]'::jsonb;

WITH ranked AS (
    SELECT
        id,
        footprint_id,
        outcome,
        check_method,
        http_status,
        checked_at,
        notes,
        ROW_NUMBER() OVER (PARTITION BY footprint_id ORDER BY checked_at DESC, id DESC) AS rn,
        COUNT(*) OVER (PARTITION BY footprint_id) AS total_attempts
    FROM public.verification_results
),
history_agg AS (
    SELECT
        footprint_id,
        jsonb_agg(
            jsonb_build_object(
                'id', id,
                'outcome', outcome,
                'check_method', check_method,
                'http_status', http_status,
                'checked_at', checked_at,
                'notes', notes
            )
            ORDER BY checked_at ASC, id ASC
        ) AS hist
    FROM ranked
    WHERE rn > 1
    GROUP BY footprint_id
)
UPDATE public.verification_results vr
SET attempts = GREATEST(vr.attempts, r.total_attempts),
    last_verified_at = COALESCE(vr.last_verified_at, r.checked_at),
    verification_history = COALESCE(h.hist, vr.verification_history)
FROM ranked r
LEFT JOIN history_agg h ON h.footprint_id = r.footprint_id
WHERE vr.id = r.id
  AND r.rn = 1;

DELETE FROM public.verification_results vr
USING (
    SELECT
        id,
        ROW_NUMBER() OVER (PARTITION BY footprint_id ORDER BY checked_at DESC, id DESC) AS rn
    FROM public.verification_results
) d
WHERE vr.id = d.id
  AND d.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS uq_verification_results_footprint_id
    ON public.verification_results (footprint_id);

CREATE OR REPLACE FUNCTION public.upsert_verification_result(
    p_user_id UUID,
    p_footprint_id UUID,
    p_deletion_request_id UUID,
    p_outcome TEXT,
    p_check_method TEXT,
    p_http_status INTEGER,
    p_api_confirmed_absent BOOLEAN,
    p_notes TEXT,
    p_next_check_at TIMESTAMPTZ
)
RETURNS public.verification_results
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_row public.verification_results;
BEGIN
    INSERT INTO public.verification_results (
        user_id, footprint_id, deletion_request_id, outcome, check_method,
        http_status, api_confirmed_absent, notes, checked_at, last_verified_at,
        attempts, next_check_at
    )
    VALUES (
        p_user_id, p_footprint_id, p_deletion_request_id, p_outcome, p_check_method,
        p_http_status, p_api_confirmed_absent, p_notes, now(), now(),
        1, p_next_check_at
    )
    ON CONFLICT (footprint_id) DO UPDATE
        SET deletion_request_id = EXCLUDED.deletion_request_id,
            verification_history = public.verification_results.verification_history || jsonb_build_array(
                jsonb_build_object(
                    'outcome', public.verification_results.outcome,
                    'check_method', public.verification_results.check_method,
                    'http_status', public.verification_results.http_status,
                    'checked_at', COALESCE(public.verification_results.last_verified_at, public.verification_results.checked_at),
                    'notes', public.verification_results.notes
                )
            ),
            outcome = EXCLUDED.outcome,
            check_method = EXCLUDED.check_method,
            http_status = EXCLUDED.http_status,
            api_confirmed_absent = EXCLUDED.api_confirmed_absent,
            notes = EXCLUDED.notes,
            last_verified_at = now(),
            attempts = public.verification_results.attempts + 1,
            next_check_at = EXCLUDED.next_check_at
    RETURNING * INTO v_row;
    RETURN v_row;
END;
$$;

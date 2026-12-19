-- Item 16: Backfill summary_stats.live_platforms for existing non-simulated campaigns
-- so removing the "missing key arms every platform" fallback does not silently disable
-- campaigns that were already created before explicit per-platform opt-in became mandatory.

UPDATE public.erasure_campaigns
SET summary_stats = jsonb_set(
    COALESCE(summary_stats, '{}'::jsonb),
    '{live_platforms}',
    COALESCE(to_jsonb(target_platforms), '[]'::jsonb),
    true
)
WHERE is_simulation = false
  AND NOT (COALESCE(summary_stats, '{}'::jsonb) ? 'live_platforms');

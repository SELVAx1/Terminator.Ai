-- Terminator Phase 1: Private Supabase Storage Bucket & Folder RLS

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
    'terminator-evidence',
    'terminator-evidence',
    false,
    10485760,
    ARRAY['application/json', 'text/plain', 'image/png', 'image/jpeg', 'application/pdf']
)
ON CONFLICT (id) DO NOTHING;

-- Enforce path prefix: {user_id}/{campaign_id}/{footprint_id}/{filename}
DROP POLICY IF EXISTS "evidence_bucket_select_own" ON storage.objects;
CREATE POLICY "evidence_bucket_select_own" ON storage.objects
    FOR SELECT TO authenticated
    USING (
        bucket_id = 'terminator-evidence'
        AND (storage.foldername(name))[1] = auth.uid()::text
    );

DROP POLICY IF EXISTS "evidence_bucket_insert_own" ON storage.objects;
CREATE POLICY "evidence_bucket_insert_own" ON storage.objects
    FOR INSERT TO authenticated
    WITH CHECK (
        bucket_id = 'terminator-evidence'
        AND (storage.foldername(name))[1] = auth.uid()::text
    );

DROP POLICY IF EXISTS "evidence_bucket_delete_own" ON storage.objects;
CREATE POLICY "evidence_bucket_delete_own" ON storage.objects
    FOR DELETE TO authenticated
    USING (
        bucket_id = 'terminator-evidence'
        AND (storage.foldername(name))[1] = auth.uid()::text
    );

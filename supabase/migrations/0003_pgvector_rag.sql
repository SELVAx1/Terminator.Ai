-- Terminator Phase 1 (Schema Readiness for Phase 6 RAG): pgvector Knowledge Base

CREATE TABLE IF NOT EXISTS public.policy_documents (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    platform_id uuid NOT NULL REFERENCES public.social_platforms(id) ON DELETE CASCADE,
    document_type text NOT NULL CHECK (document_type IN ('privacy_policy', 'api_docs', 'removal_guide', 'terms')),
    title text NOT NULL,
    source_url text NOT NULL,
    is_official boolean NOT NULL DEFAULT true,
    jurisdiction text NOT NULL DEFAULT 'global',
    effective_date date,
    last_verified_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    document_version text NOT NULL DEFAULT '1.0',
    content_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now())
);

CREATE INDEX IF NOT EXISTS idx_policy_documents_platform_official
    ON public.policy_documents (platform_id, is_official, last_verified_at DESC);

CREATE TABLE IF NOT EXISTS public.policy_chunks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id uuid NOT NULL REFERENCES public.policy_documents(id) ON DELETE CASCADE,
    chunk_index integer NOT NULL,
    chunk_text text NOT NULL,
    embedding vector(1536),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT timezone('utc', now()),
    CONSTRAINT uq_policy_chunk_doc_idx UNIQUE (document_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_policy_chunks_embedding
    ON public.policy_chunks USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

ALTER TABLE public.policy_documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.policy_chunks ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "policy_documents_select_authenticated" ON public.policy_documents;
CREATE POLICY "policy_documents_select_authenticated" ON public.policy_documents
    FOR SELECT TO authenticated USING (true);

DROP POLICY IF EXISTS "policy_chunks_select_authenticated" ON public.policy_chunks;
CREATE POLICY "policy_chunks_select_authenticated" ON public.policy_chunks
    FOR SELECT TO authenticated USING (true);

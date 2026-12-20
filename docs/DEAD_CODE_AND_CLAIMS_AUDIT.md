# Dead Code & Claims Audit Report

> Generated before removing any code. Nothing is deleted in this commit.
> Classification rules:
> - **Unambiguously dead:** Zero references anywhere outside its own definition file (neither production code nor tests). Safe to remove after committing this report.
> - **Test-only (kept):** Exercised by automated tests as part of a real contract or worker interface; **never deleted** merely because only tests call it.
> - **Ambiguous (kept as open question):** Potentially intended for future work, deployment, or schema documentation; left untouched pending review.

---

## 1. Unreferenced Modules, Classes & Functions

### Unambiguously Dead (0 references in source or tests)

| Symbol / File | Location | Notes |
| :--- | :--- | :--- |
| `agents/shared/contracts/tool_registry.py` | Entire module (45 lines) | Defines `ToolContract` and `TOOL_CONTRACTS`; never imported anywhere in `backend/`, `agents/`, `workers/`, `knowledge_base/`, or `tests/`. Also contains stale claims (`pgvector RAG`, `initiate_authorized_account_deletion`). |
| `AgentTaskRecord` | `agents/shared/schemas/workflow.py:23` | Pydantic model never referenced outside its own definition. |
| `get_credential_provider` | `backend/api/deps.py:63` | FastAPI dependency helper never referenced outside its own definition (`get_connector_registry` instantiates `CredentialProvider` directly). |
| `has_required_auth_cookies` | `backend/services/connect_session_service.py:106` | Superseded by `validate_storage_state` and `has_valid_session_cookie`; never called anywhere. |
| `build_verification_counts` | `backend/services/conversation_service.py:1241` | Helper never referenced outside its own definition (`report_service.py` computes verification counts directly). |

### Test-Only Symbols (Kept — Never Deleted)

| Symbol / File | Location | Referenced By |
| :--- | :--- | :--- |
| `workers/discovery_worker.py` (`DiscoveryWorker`) | `workers/discovery_worker.py:14` | `tests/evaluation/test_framework_evaluation.py` |
| `workers/request_monitor.py` (`RequestMonitorWorker`) | `workers/request_monitor.py:11` | `tests/evaluation/test_framework_evaluation.py` |
| `workers/verification_worker.py` (`VerificationWorker`) | `workers/verification_worker.py:13` | `tests/evaluation/test_framework_evaluation.py` |
| `LLMAdvisoryError` | `agents/shared/orchestration/llm_adapter.py:45` | 2 test modules (raised internally at runtime) |
| `InvalidStateTransitionError` | `agents/shared/orchestration/state_machine.py:108` | 1 test module (raised internally at runtime) |
| `PlaywrightBrowserPage` | `backend/integrations/social_media/browser/playwright_page.py:104` | 5 test modules (instantiated by `create_playwright_page_factory`) |
| `capture_safe_screenshot` | `backend/integrations/social_media/browser/redaction.py:6` | 1 test module |
| `get_persistent_profile_path` | `backend/integrations/social_media/browser/session_manager.py:120` | 1 test module (called internally by `SessionManager`) |
| `create_app` | `backend/main.py:42` | 11 test modules (called internally by `app = create_app()`) |
| `validate_account_deletion_authorization` | `backend/security/consent_guard.py:93` | `tests/common/test_security.py` (kept per consent-guard contract) |
| `cookie_matches_domain` | `backend/security/vault.py:312` | 1 test module (called internally by vault validation) |
| `render_comparison_table` | `backend/services/framework_comparison.py:217` | 1 test module (intentional refusal guard for shared-pipeline tables) |
| `audit_knowledge_base_freshness` | `knowledge_base/ingestion/verify_freshness.py:25` | 1 test module |

### Frontend Check

- `frontend/src/App.tsx`: imported by `main.tsx` (excluded from scan).
- `frontend/src/vite-env.d.ts`: TypeScript ambient declarations (required by Vite).
- No dead frontend components or page modules detected.

---

## 2. Unreachable / Partially Wired Code Paths & Open Questions

1. **Ephemeral profile machinery (`ephemeral_profile`, `allocate_profile_dir`, `wipe_profile`):**
   - **Status:** Still actively used in production for **isolated `storageState` health probes** inside `backend/services/connect_session_service.py:161` (`with session_manager.ephemeral_profile(user_id, platform) as probe_dir:`).
   - **Action:** **Keep** — not dead code.
2. **Supabase migration `supabase/migrations/0003_pgvector_rag.sql`:**
   - **Status:** Defines pgvector tables/functions that **no runtime code** in `backend/`, `agents/`, or `workers/` queries. `RAGPolicyService` loads the 4 local markdown files into memory using `DeterministicHashEmbedder` (feature-hash vector + lexical token matching).
   - **Open Question:** Keep `0003_pgvector_rag.sql` as optional future schema (clearly documented as unused at runtime), or remove it in a future migration cleanup? **Left untouched pending decision.**
3. **Standalone `workers/` package (`DiscoveryWorker`, `RequestMonitorWorker`, `VerificationWorker`):**
   - **Status:** Tested in `tests/evaluation/test_framework_evaluation.py` and not wired into the FastAPI runtime (`routes_consents.py` runs `execution_jobs` in-process via `asyncio.create_task`).
   - **Open Question:** Wire these workers into a dedicated background runner process when scaling past a single instance, or keep as reference/test harnesses? **Kept untouched.**
4. **`account_deletion` enum & guard helper (`consent_guard.py:93`):**
   - **Status:** `POST /api/v1/consents` returns `501 Not Implemented` for `account_deletion`; `validate_account_deletion_authorization` stays tested for future opt-in implementation behind a flag. **Kept untouched (per constraint not to touch consent logic).**
5. **`frontend/src/types/terminator.ts:222` (`FrameworkBenchmarkMetrics`):**
   - **Status:** TypeScript interface name retains the word `Benchmark` even though the UI now renders shared-pipeline advisory summaries marked `Simulated`.
   - **Open Question:** Rename to `AdapterSummaryMetrics` in a follow-up UI refactor? **Noted here.**

---

## 3. README, Docstring & Comment Claims That Disagree With the Code

| Location | Current Claim | Reality in Code | Planned Fix (Part C) |
| :--- | :--- | :--- | :--- |
| `backend/services/rag_service.py:1,20,79` | Describes retrieval as *"RAG retrieval service"* with *"semantic relevance"*. | Indexes 4 local markdown files with `DeterministicHashEmbedder` (1536-dim SHA-256 feature-hash vector = **lexical token overlap**, not neural/semantic embeddings). `0003_pgvector_rag.sql` is unused at runtime. | Update docstrings/comments to describe retrieval honestly as **deterministic lexical hash-vector scoring over local markdown**, with no runtime pgvector query. |
| `knowledge_base/ingestion/ingest.py:1,26` | Docstring says *"and pgvector ingestion"* / *"offline RAG"*. | Only parses markdown, builds chunks, and computes deterministic feature-hash vectors; does not write to pgvector. | Update docstring to match actual implementation. |
| `README.md:29,139` | Lists migrations `0001–0013` (missing `0014_extension_connect_codes.sql`) and mentions `pgvector` without noting it is unused at runtime. | `supabase/migrations/` now contains `0001`–`0014`; `0003_pgvector_rag.sql` is not queried by the running backend. Also needs Chrome MV3 extension (`extension/`) documented as primary connect path. | Update `README.md` to list `0001`–`0014`, note `0003_pgvector_rag.sql` is unused at runtime (local lexical hash retrieval), and state clearly that in-app adapter comparison is hardcoded `simulated: true`. |
| `backend/services/framework_comparison.py:149` | Already sets `simulated: True`, `sdk_independent_execution: False`, and refuses table rendering via `render_comparison_table()`. | Prompt string inside `run_framework_stage` still says `"Benchmark discovery and plan"`, and `VerificationResultCard.tsx` opens `"Provider Adapter Details"`. | Double-check UI wording (`AgentActivityPage.tsx` already displays `Simulated` badge and disclaims shared pipeline); update `"Benchmark discovery and plan"` prompt literal in `framework_comparison.py` to `"Simulated adapter summary"`. |
| `backend/tools/gateway.py` / `README.md` | Ensure no UI/doc text implies in-app adapter summaries are real SDK measurements. | Verified `AgentActivityPage.tsx:80` already states *"No side-by-side SDK benchmark is fabricated inside the live product."* and `README.md:242` marks summaries `simulated: true`. | Keep explicit disclaimer aligned everywhere; note in `README.md` that `framework_comparison.py` is hardcoded `simulated: true`. |

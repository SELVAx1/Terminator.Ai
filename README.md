# Terminator – Autonomous Social Media Digital Footprint Discovery, Erasure and Privacy Management System

Terminator helps users discover publicly accessible personal information across social media platforms, classify identity matches and sensitivity, plan and execute authorized removals through an isolated browser-session connector, and verify outcomes with dual-view evidence.

It implements **one shared application** with **two swappable agent-framework adapters** sharing the exact same backend, database, guards, and tool gateway:
- **Google ADK** (`AGENT_FRAMEWORK=google_adk`)
- **Microsoft Azure AI Foundry** (`AGENT_FRAMEWORK=azure_foundry`)

---

## Supported Platforms (Priority Order)

1. **Twitter (X)** — Priority 1
2. **Instagram** — Priority 2
3. **Facebook** — Priority 3
4. **Reddit** — Priority 4

---

## Repository Structure

```text
Terminator/
├── extension/         # Chrome Manifest V3 extension (primary zero-CAPTCHA session connect path)
├── frontend/          # React + TypeScript + Vite + Tailwind conversational privacy UI
├── backend/           # FastAPI API, ToolGateway, Vault, SessionManager & Browser connectors
├── agents/            # Shared contracts/prompts + google_adk & azure_foundry adapters
├── knowledge_base/    # Local markdown policy docs & deterministic lexical hash-vector parser
├── workers/           # Discovery, request monitor (zero mutation retries) & verification workers
├── supabase/          # PostgreSQL migrations (0001–0014), RLS policies & seed.sql
├── tests/             # Unit, integration, security, manual canary & trace-checked eval suites
├── .env.example       # Environment template
├── pyproject.toml     # Python dependencies and tooling configuration
└── docker-compose.yml # Containerized deployment template
```

---

## Prerequisites

- **Python** `>= 3.11` (tested on Python 3.12)
- **Node.js** `>= 18` and `npm`
- **Google Chrome** installed locally (used by Live Browser persistent-profile sessions; falls back to Playwright Chromium if absent)
- **Supabase project** (optional for full Supabase Auth + PostgreSQL + RLS persistence; local development also works with the in-memory repository when Supabase URL/key are left empty)

---

## 1. Installation & Setup

### Backend (Python)

From the repository root:

```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,browser]"
```

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,browser]"
```

Optional framework SDK extras (install if running live LLM advisory calls with Google ADK or Azure AI Foundry):

```bash
pip install -e ".[google_adk,azure_foundry]"
```

Install Playwright browser binaries (used as fallback if Chrome is not installed):

```bash
playwright install chromium
```

### Frontend (React / Vite)

```bash
cd frontend
npm install
cd ..
```

---

## 2. Environment Configuration

Copy `.env.example` to `.env` in the repository root:

```powershell
# Windows PowerShell
Copy-Item .env.example .env
```

```bash
# macOS / Linux
cp .env.example .env
```

Generate a valid Fernet key for `TOKEN_ENCRYPTION_KEY`:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Edit `.env` with your values:

- **Required for session encryption & framework choice:**
  - `TOKEN_ENCRYPTION_KEY` — 32-byte URL-safe base64 Fernet key generated above.
  - `AGENT_FRAMEWORK` — `google_adk` or `azure_foundry`.
  - `CORS_ORIGINS` — allowed SPA origins (default `http://localhost:5173`).
  - `EXTENSION_CORS_ORIGINS` — comma-separated `chrome-extension://<id>` origins allowed on `/import-from-extension` (credentials off).
  - `MAX_IMPORTED_SESSION_DAYS` — upper cap in days for imported auth-cookie TTL (default `90`).
  - `PERSISTENT_SESSION_FALLBACK_DAYS` — fallback TTL in days (default `30`, never 24h) if a platform session cookie lacks an `expires` timestamp.
  - `BROWSER_HEADLESS` — set `true` on servers without a desktop display; interactive browser connect returns `501` and exposes `interactive_browser_available: false` so clients use `storageState` import instead.
- **Supabase (leave blank to run local in-memory mode for quick testing):**
  - `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_JWT_SECRET`
- **Optional LLM keys (for live advisory answers; deterministic offline fallback works without them):**
  - `GOOGLE_API_KEY` / `ADK_DEFAULT_MODEL`
  - `AZURE_FOUNDRY_PROJECT_ENDPOINT` / `AZURE_FOUNDRY_MODEL_DEPLOYMENT`

For the frontend, create `frontend/.env` with your API URL (and Supabase public anon vars if using Supabase Auth):

```env
VITE_API_BASE_URL=http://localhost:8000/api/v1
VITE_SUPABASE_URL=https://your-project.supabase.co
VITE_SUPABASE_ANON_KEY=your-supabase-anon-key
```

---

## 3. Supabase Database Setup (If Using Supabase)

Run the SQL migrations in your Supabase SQL Editor (or via Supabase CLI) in numeric order:

1. `supabase/migrations/0001_initial_schema.sql`
2. `supabase/migrations/0002_rls_policies.sql`
3. `supabase/migrations/0003_pgvector_rag.sql` *(optional schema only — unused at runtime; see Known Limitations)*
4. `supabase/migrations/0004_storage_buckets.sql`
5. `supabase/migrations/0005_conversational_threads.sql`
6. `supabase/migrations/0006_session_import_and_blocks.sql`
7. `supabase/migrations/0007_consent_approval_card_binding.sql`
8. `supabase/migrations/0008_durable_live_sessions_and_rates.sql`
9. `supabase/migrations/0009_durable_flow_state_and_events.sql`
10. `supabase/migrations/0010_execution_jobs.sql`
11. `supabase/migrations/0011_daily_action_counters.sql`
12. `supabase/migrations/0012_backfill_campaign_live_platforms.sql`
13. `supabase/migrations/0013_verification_results_upsert.sql`
14. `supabase/migrations/0014_extension_connect_codes.sql`
15. `supabase/seed.sql`

> Never expose `SUPABASE_SERVICE_ROLE_KEY` or `TOKEN_ENCRYPTION_KEY` to `frontend/.env`.

---

## 4. Running the Application Locally

Start the **Backend** and **Frontend** in two separate terminals from the repository root:

### Terminal 1 — FastAPI Backend

```powershell
# Windows PowerShell
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

```bash
# macOS / Linux
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Backend API & interactive Swagger docs will be available at: `http://localhost:8000/api/docs`

### Terminal 2 — React Frontend

```bash
cd frontend
npm run dev
```

Open **`http://localhost:5173`** in your browser.

---

## 5. How to Use Terminator

### Simulation Sandbox Mode (Default, Safe Dry-Run)
1. Keep **Simulation Sandbox Mode** checked in the left sidebar.
2. Start a conversation or ask a question (e.g., `"How does Instagram deletion work?"`, `"Scan my Twitter @demo_user"`, or `"delete my instagram posts"`).
3. Acknowledge the demo sandbox prompt if shown, review discovered demo footprints, and test **Approve Removal** and **Adapter Activity & Logs** without touching any real social account.

### Live Browser Mode (Developer's Own Account)
1. Click **Platform Session Vault** (bottom-left of the sidebar), select a platform, accept consent, and click **Connect** to open Chrome on an isolated persistent profile directory (`%LOCALAPPDATA%/Terminator/profiles/<user_id>/<platform>` on Windows, `~/.local/share/Terminator/profiles/<user_id>/<platform>` elsewhere).
   - Sign-in is verified strictly by the platform's session cookie (`sessionid` on Instagram, `auth_token` on X, `xs` on Facebook, `reddit_session` on Reddit).
   - If a platform's anti-bot challenge blocks the Playwright-launched Chrome login window, you can either sign in once on that profile directory using normal Chrome or paste a Playwright `storageState` JSON in the **Advanced Fallback** drawer inside the Vault modal.
2. Uncheck **Simulation Sandbox Mode** in the left rail and check your platform(s) under **Live Mode Opt-In (per platform)**. Leaving `live_platforms` empty with simulation off enters an explicit `needs_setup` state rather than silently running demo discovery or arming all platforms.
3. Ask Terminator to scan your posts (include your `@username` or profile URL for best profile discovery). How-to questions (e.g., `"how do I clean up my insta"`) answer with policy guidance and offer a quick-reply scan; scope changes (e.g., `"and twitter too"`) propose the switch and apply only after confirmation (`"yes"`).
4. Review discovered items and click **Approve Removal** on the **Explicit Deletion Consent Required** card. Approval immediately returns `202` with a durable `job_id` (`GET /api/v1/consents/jobs/{job_id}`) and streams progress/results over header-authenticated SSE (`Authorization: Bearer <jwt>`).

---

## 6. Running Tests & Checks

```powershell
# Python linter
.\.venv\Scripts\ruff.exe check backend agents tests

# Full backend + integration + evaluation suite (canary skipped by default)
.\.venv\Scripts\python.exe -m pytest -q

# Frontend TypeScript check + production build
cd frontend
npm run build
```

### Manual Weekly Live Canary (Never Run in CI)

To verify platform selectors against a **dedicated throwaway account** by hand (never using CI secrets):

```powershell
$env:TERMINATOR_CANARY_ENABLED = "1"
$env:TERMINATOR_CANARY_PLATFORM = "twitter"
$env:TERMINATOR_CANARY_STORAGE_STATE_PATH = "C:\path\to\throwaway_storage_state.json"
$env:TERMINATOR_CANARY_TARGET_URL = "https://x.com/<throwaway>/status/<id>"
$env:TERMINATOR_CANARY_ITEM_ID = "<id>"
.\.venv\Scripts\python.exe -m pytest tests/canary/test_live_canary.py -v
```

The canary is skipped by default and refuses to run whenever `CI` is set.

---

## Security Design & Known Limitations

- **Zero Passwords Stored:** Passwords and TOTP seeds are never requested, accepted, logged, or sent to any AI model. Vault rows require a decryptable Fernet secret to report `connected` (a corrupt ciphertext reports `corrupt_ciphertext` separately from `not_connected`).
- **Idle Cookie Encryption:** Persistent browser profile session files are Fernet-encrypted between sessions (atomic temp file + `fsync` + `os.replace` before removing plaintext) and deleted strictly on user disconnect, detected expiry, or fail-safe orphan sweep (>24h old). While Chrome is actively running, it writes its working profile to disk in plaintext.
- **Canonical Ownership Guard:** Both classification and the deletion action layer compare the item's canonical author handle against the authenticated session handle. Mismatches score `0.15` (`REQUIRES_USER_REVIEW`), missing handles score `0.40`, and only exact matches (`CONFIRMED_MATCH` + `authenticated_handle_match`) can be deleted.
- **Atomic Single-Use Consent & Async Jobs:** `POST /api/v1/consents` requires a server-issued, single-use, action-scoped `approval_card_id` consumed atomically via unique FK index. Duplicate footprints (`duplicate_of_id`) are skipped in both execution loops. Account deletion (`action_type="account_deletion"`) is disabled and returns `501` until implemented behind a flag with a throwaway-account test.
- **Durable Runtime & Header-Only SSE:** Live sessions use heartbeat-based stale reclaim (`90s`), rate limits use row-per-call counters with `GREATEST` cooldowns, destructive budgets persist per account per day in `daily_action_counters` across reconnect/expiry, verification results upsert one row per `footprint_id` (keeping `attempts`, `last_verified_at`, and `verification_history`), and SSE rejects `?access_token=` query-string JWTs.
- **Honest Outcomes & Loud Errors:** Failed deletions are recorded once and skipped (`0` mutation retries). Platform blocks halt remaining actions under an escalating cooldown (`24h` → `72h` → `7d`) that resets only after a clean post-cooldown run. Non-browser connectors return `UNVERIFIABLE` (never `LOGGED_IN`). Configured live LLM SDK errors raise `LLMAdvisoryError` instead of silently falling back to empty text. Verification distinguishes `CONFIRMED_REMOVED`, `PUBLICLY_INACCESSIBLE`, `VISIBILITY_CHANGED`, `STILL_PUBLICLY_AVAILABLE`, and `INCONCLUSIVE` using structural `404`/`410` + login-wall detection and single-session batch profile diffs.
- **Automated Access Limits:** Automated browser interaction may conflict with platform Terms of Service and trigger CAPTCHAs or checkpoints; live mode is off by default and intended only for testing on your own account. No CAPTCHA solving, stealth patches, randomized human-mimicry delays, or proxy rotation exist anywhere in this codebase.
- **Policy Retrieval (Lexical, Not Semantic/pgvector):** `RAGPolicyService` indexes the 4 local markdown files in memory using `DeterministicHashEmbedder` (a deterministic 1536-dim SHA-256 feature-hash vector providing **lexical token overlap**, not neural semantic similarity). Migration `0003_pgvector_rag.sql` is schema-only and is not queried at runtime.
- **Pipeline, Evaluation & Adapter Architecture:** The product runs **one shared deterministic pipeline** (`SharedAgentToolSet`) with two advisory provider adapters (`google_adk` and `azure_foundry`). `framework_comparison.py` is hardcoded `simulated: true` — the in-app adapter summaries are **not** real SDK measurements or side-by-side benchmarks. Recorded evaluation traces are scored independently by `tests/evaluation/trace_checker.py` (ignoring simulator self-reports). Separate SDK-native benchmark results belong in the project report (e.g., the standalone Dec 13 triage benchmark on `gemini-3.1-flash-lite`, 30 tickets × 2 sequential repeats on a free tier: p95 6.5s vs 10.1s, wall 162s vs 197s, cold start 723ms vs 424ms, 89.7% pass both sides, 84 vs 50 LOC — noting the T20/T23 escalation/tool-scoring caveat, T29 as a genuine miss, and that 30 sequential cases cannot resolve a ~4% gap).

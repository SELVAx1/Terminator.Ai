# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

### Setup

```powershell
# Backend (Python 3.11+)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,browser]"
playwright install chromium

# Frontend
cd frontend && npm install && cd ..
```

### Development servers

```powershell
# Backend (Terminal 1)
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload

# Frontend (Terminal 2)
cd frontend && npm run dev
```

### Tests and linting

**Always run tests via `test.ps1`**, not bare `python -m pytest` or `pytest`. The `python`
command on PATH resolves to the system Python, which does not have Playwright installed.
That silently converts every Playwright-dependent test into a `ModuleNotFoundError` and
produces a plausible-looking set of "pre-existing" failures that can hide real regressions.
`test.ps1` always uses `.venv\Scripts\python.exe` and exits with a clear error if the venv
does not exist.

```powershell
# Lint
.\.venv\Scripts\ruff.exe check backend agents tests

# All tests (canary skipped by default)
.\test.ps1 -q

# Single test file
.\test.ps1 tests/common/test_conversation_flow.py -v

# Single test by name
.\test.ps1 -k "test_name" -v

# Frontend type check + build
cd frontend && npm run build
```

### Manual live canary (never run in CI, throwaway account only)

```powershell
$env:TERMINATOR_CANARY_ENABLED = "1"
$env:TERMINATOR_CANARY_PLATFORM = "twitter"
$env:TERMINATOR_CANARY_STORAGE_STATE_PATH = "C:\path\to\throwaway_state.json"
.\.venv\Scripts\python.exe -m pytest tests/canary/test_live_canary.py -v
```

---

## Architecture

### Dual-framework, single pipeline

Terminator runs **one shared deterministic pipeline** (`SharedAgentToolSet` in `agents/shared/orchestration/pipeline.py`) with **two swappable LLM advisory adapters** selected by `AGENT_FRAMEWORK`:

- `google_adk` → `agents/google_adk/`
- `azure_foundry` → `agents/azure_foundry/`

The adapters provide LLM-powered advisory text only. All tool calls, ownership checks, consent enforcement, and mutations go through the **single `ToolGateway`** (`backend/tools/gateway.py`), which is adapter-agnostic. The in-app framework comparison (`backend/services/framework_comparison.py`) is hardcoded `simulated: true` and is not a real benchmark.

### Request flow

```
React SPA → FastAPI routes (backend/api/routes_*.py)
           → ToolGateway (backend/tools/gateway.py)
               → SocialConnectorRegistry → BrowserSessionConnector (Playwright / Chrome)
                                         → SimulatedSocialConnector (simulation mode)
               → TerminatorRepository (Supabase or in-memory)
               → RAGPolicyService (lexical hash-vector over local markdown, NOT pgvector)
               → Security layer: consent_guard, vault, rate_limiter, sanitization
```

### Five pipeline stages (run sequentially per campaign)

1. **Discovery** — scrapes public footprints per platform via `discover_platform_footprints`
2. **Classification** — ownership match + sensitivity scoring (`backend/services/classification_service.py`)
3. **Privacy Planning** — advisory plan from LLM adapter + RAG policy lookup
4. **Deletion Execution** — atomic single-use consent gated removal; async `execution_jobs` via `asyncio.create_task`
5. **Verification** — post-removal structural 404/410 + login-wall detection; upserts one row per `footprint_id`

### Key design invariants

- **Ownership guard:** Items are only deleteable when canonical author handle exactly matches the authenticated session handle (`CONFIRMED_MATCH` + `authenticated_handle_match`). Missing handles score `0.40`; mismatches score `0.15` (`REQUIRES_USER_REVIEW`).
- **Atomic consent:** `POST /api/v1/consents` requires a server-issued, single-use `approval_card_id` consumed via unique FK index. Duplicates (`duplicate_of_id`) are skipped in both discovery and execution.
- **Run mode lock:** Campaign `run_mode` (`simulation` / `live`) is resolved once and stored; it cannot change mid-campaign. `live_platforms` must be explicitly opted in — leaving it empty with simulation off enters `needs_setup`.
- **Zero mutation retries:** Failed deletions are recorded once and skipped. Platform blocks escalate cooldowns (`24h → 72h → 7d`) that reset only after a clean post-cooldown run.
- **SSE auth:** Streaming results use header-only JWT (`Authorization: Bearer`). Query-string JWTs (`?access_token=`) are rejected.
- **Account deletion disabled:** `action_type="account_deletion"` returns `501` and is behind a flag for future implementation.

### Browser session connector

`BrowserSessionConnector` (`backend/integrations/social_media/browser/connector.py`) drives Playwright against isolated persistent Chrome profiles at `%LOCALAPPDATA%/Terminator/profiles/<user_id>/<platform>`. Session cookies are Fernet-encrypted at rest between sessions (atomic `fsync`+`os.replace`). The Chrome MV3 extension (`extension/`) is the primary zero-CAPTCHA session import path; `storageState` JSON paste is the fallback.

### Database

Supabase PostgreSQL with 14 migrations (`supabase/migrations/0001`–`0014`). Migration `0003_pgvector_rag.sql` is schema-only — no runtime code queries pgvector; `RAGPolicyService` does in-memory lexical hash-vector scoring over `knowledge_base/` markdown files. Local development works with the in-memory repository when Supabase env vars are absent.

### Workers package

`workers/` (`DiscoveryWorker`, `RequestMonitorWorker`, `VerificationWorker`) are tested in `tests/evaluation/` but are not wired into the FastAPI runtime. The FastAPI backend runs execution jobs in-process via `asyncio.create_task`.

### Test layout

- `tests/common/` — unit tests for security, consent, state machine, vault, pipeline, conversation flow
- `tests/integrations/` — Playwright / browser session connector integration tests (require live browser)
- `tests/evaluation/` — evaluation suite with trace checker scoring (`trace_checker.py`)
- `tests/canary/` — manual weekly live canary (guarded by `TERMINATOR_CANARY_ENABLED`; never runs in CI)

### Ruff configuration

Line length 100, target Python 3.11, `B008` ignored (FastAPI dependency patterns).

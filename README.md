# Terminator – Autonomous Social Media Digital Footprint Discovery, Erasure and Privacy Management System

Terminator helps users discover publicly accessible personal information across social media platforms, classify identity matches and sensitivity, plan and execute removals through an authenticated browser-session connector, and verify outcomes with dual-view evidence.

It implements **one shared application** with **two swappable agent-framework adapters** and a side-by-side comparison view:
- **Google ADK** (`AGENT_FRAMEWORK=google_adk`)
- **Microsoft Azure AI Foundry** (`AGENT_FRAMEWORK=azure_foundry`)

## Conversational Privacy Workflow & Modes
- **Single-Screen Thread UI ([CampaignConversationPage](frontend/src/pages/CampaignConversationPage.tsx)):** One campaign thread with typed cards (`agent_question`, `user_answer`, `secure_entry_link`, `discovered_item_card`, `challenge_card`, `approval_card`, `progress_update`, `result`) streamed over SSE (`POST /api/v1/campaigns/{id}/messages` & `GET /api/v1/campaigns/{id}/events`), with Footprints, Verification Reports, and ADK-vs-Azure comparison in slide-over drawers.
- **Strict Security Invariants:**
  - Passwords are never entered, accepted, or stored anywhere. Live access uses user-exported browser session cookies (`storageState` JSON) via `SecureVaultModal` (`POST /api/v1/accounts/vault/{platform}/import-session`), encrypted with Fernet and hydrated into an isolated `0700` context.
  - Deletions require clicking the button in `ApprovalCard` (`POST /api/v1/consents/approve-card` with a single-use `confirm_token` scoped to exact `footprint_ids`) and run single-shot with zero retries on failed mutations.
  - Platform blocks transition the session to `BLOCKED` with an escalating cooldown (`24h` -> `72h` -> `7d`), halting remaining actions cleanly; `NEEDS_USER` challenges let the user resolve checkpoints directly in the live session.
- **Execution Modes:** Simulation Sandbox Mode (`is_simulation=true`) is enabled by default for safe testing. Live mode is off by default and enabled per platform explicitly by the user.
- **End-of-Run ADK vs Azure Comparison:** Click **ADK vs Azure & Logs** (or **Compare ADK vs Azure** on any result card) to inspect `GET /api/v1/campaigns/frameworks/compare`.

## Access Layer & Platform Priority
All platforms use a unified **Browser-Session Connector** backed by an encrypted **Session Vault** (`storageState` cookies imported by the user, no passwords stored) and isolated `0700` `tmpfs` browser profiles (no OAuth, no platform tokens):
1. **Twitter (X)** — Priority 1 (with canary)
2. **Instagram** — Priority 2 (with canary)
3. **Facebook** — Priority 3 (selector config + canary)
4. **Reddit** — Priority 4 (selector config + canary)

## Documentation
- [System Architecture](docs/architecture.md)
- [Agent Workflow & State Machine](docs/agent_workflow.md)
- [Supabase Database Design](docs/database_design.md)
- [Project Folder Structure](docs/folder_structure.md)
- [Security, Vault & Failure-Mode Guards](docs/security.md)
- [Evaluation Plan & Build Order](docs/evaluation_plan.md)
- [How to Run](HOW_TO_RUN.md)

## Quick Start
See [HOW_TO_RUN.md](HOW_TO_RUN.md) for complete setup, Supabase migrations, running backend + frontend, and running tests/evaluation.

## Known Limitations
- Automated browser access to these social platforms sits outside their terms of service.
- Live mode is off by default and exists to demonstrate the capability end to end on the developer's own account only (via explicit per-platform session import).
- The evaluated Google ADK vs. Azure AI Foundry comparison runs entirely in simulation against `SimulatedSocialConnector` without touching any live platform.
- No evasion, stealth patches, randomized human-mimicry delays, or proxy rotation are implemented anywhere.

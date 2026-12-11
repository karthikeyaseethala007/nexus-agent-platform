# Phase 3C.4D Step 2F Decision Report: Stage A Preflight Preparation

**Project:** Nexus Agent Platform  
**Phase:** `3C.4D Step 2F` — Operator Decisions & Stage A Preflight Preparation  
**Date:** `2026-11-28`

---

## 1. Final Step 2F Decision (§12)

* **Final Status:** **`PENDING_OPERATOR_DECISIONS`** *(Stage A Preflight Readiness = **`NOT_READY`**; NEVER `AUTHORIZED_FOR_LIVE_EXECUTION`)*

All 15 Step 2E guardrail invariants are intact (`133 / 133` offline tests passing, `OF-2D-01` & `OF-2C-04` resolved in code, protected hashes unchanged). However, Stage A zero-network preflight cannot pass until the operator supplies the missing non-secret configuration inputs and provisions isolated non-production `CENTRAL` credentials.

---

## 2. Provenance & Remaining Blockers

| Category | Exact Verified State |
| :--- | :--- |
| **Directly Inspected Facts** | Step 2E guardrails verified intact across all 15 invariants (`step2e-guardrail-integrity-report.md`); `OF-2D-01` & `OF-2C-04` resolved; protected & Step 2E hashes match baseline byte-for-byte; `max_request_cost_usd=None`; all 3 live locks disabled; `NO_MATCHING_ENV_VARS_SET`. |
| **Operator-Supplied Values Observed** | **None.** `TTS_PROVIDER_DECISION=PENDING`; `MAX_REQUEST_COST_USD=PENDING`; sandbox `voice_id`, `workspace_tier`, and `verified_usd_rate` absent. |
| **Missing Information / Blockers** | (1) Operator selection of `Cartesia` OR `ElevenLabs` + sandbox `voice_id` + actual `workspace_tier` `verified_usd_rate`; (2) Explicit numeric `max_request_cost_usd <= 50.0`; (3) Out-of-band `CENTRAL` credentials (`OPENROUTER` in `__nexus_central__` + `control_model_configs` binding `openai/gpt-4o-mini`, `NEXUS_SANDBOX_DEEPGRAM_API_KEY`, and `NEXUS_SANDBOX_{CARTESIA|ELEVENLABS}_API_KEY`). |
| **Unverified Live / Runtime Items** | Remote PostgreSQL/KMS state (not attached locally), real provider WebSocket/HTTPS latency, and real TTS workspace credit billing conversion remain unverified. |

---

## 3. Separate Stage B Authorization Reminder (§9)

Even after Stage A prerequisites become ready, Stage B live execution will still require a separate written operator authorization specifying: sandbox environment, exact providers, exact model (`openai/gpt-4o-mini`), selected TTS voice, `1` session, `1` concurrent session, `<= 300s` duration, numeric `max_request_cost_usd`, global budget `<= USD 50`, synthetic PCM16 `16 kHz` mono audio only, `<= 4,096` char TTS input, explicit test purpose, operator identity, and ISO-8601 timestamp. No Stage B authorization was created or inferred here.

Stopped cleanly after Step 2F evidence creation with zero live execution authorization.

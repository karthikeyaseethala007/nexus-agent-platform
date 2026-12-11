# Phase 3C.4D Step 2H Final Decision Report

**Project:** Nexus Agent Platform  
**Phase:** `3C.4D Step 2H` — Budget Validation, Cartesia Voice Shortlist & Final Offline Readiness Review  
**Date:** `2026-11-28`

---

## 1. Final Status

**`BLOCKED_BY_BUDGET_ENFORCEMENT`** *(Stage A, Stage B, and live Step 3 NOT authorized or started; no live execution allowed)*

---

## 2. Exact Decision Basis (Distinguishing Proposed Values from Verified Enforcement)

1. **Budget Mathematics (`PASS` as Proposed Paper Model):**
   - `1` Deepgram `nova-3` 300s session (`$0.038501` rounded w/ `+1e-6`) + `20` OpenRouter `openai/gpt-4o-mini` turns (`4000` in / `1024` out = `$0.0012144` raw -> `$0.001215` rounded; `20x` = `$0.024300`) + `20` Cartesia `sonic-3` turns (`4096` chars/turn = `81,920` credits @ provisional Startup overage-equivalent `$45/1M` = `$3.686400` / `$3.686420` per-turn rounded) totals **`$3.749188` raw** / **`$3.749221` guardrail-rounded** (`+10%` margin = **`$4.1241` <= `$4.13 USD`**; single-request max = `$0.184321 <= $0.21 USD`).
2. **Budget Enforcement Blockers (`BLOCKED` — Task 4 Fail & Task 3 Missing Bounds):**
   - **Cumulative Per-Turn TTS Char Cap Missing (`BLOCKED`):** `CartesiaIncrementalTTSSession.send_text` enforces NO cumulative `4,096`-character limit across clauses in one turn ([cumulative_tts_limit_audit.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4d-step-2h/cumulative_tts_limit_audit.md)).
   - **Session TTS Char (`81,920`) & 20-Turn / `41`-Request Enforcement Missing in Defaults:** `SandboxGuardrailConfig` defaults (`max_requests=100`, `max_prompts=50`, `max_sessions=10`, `max_concurrent_sessions=2`, `max_spend_usd=50.0`) do not enforce `1` session, `20` turns, `81,920` TTS chars, or `$4.13` unless configured explicitly; even with `max_spend_usd=4.13`, 22 TTS turns fit under `$4.13`.
   - **Cartesia Included Credits vs Overage-Disabled State Unrepresented:** Code cannot inspect or guarantee Startup included balance (`>= 81,920` credits) or overage-disabled hard-stop behavior.
   - **OpenRouter `4,000`-Token Policy Tightening Needed:** `OpenRouterBudgetPolicy.standard_input_token_limit` defaults to `272,000` (must be set explicitly `<= 4,000` / `<= 128,000`).
3. **Remaining Operator & Configuration Blockers:**
   - **`VOICE_SELECTION_PENDING`:** Zero verified stock Cartesia voice UUIDs in repository ([cartesia_voice_shortlist.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4d-step-2h/cartesia_voice_shortlist.md)).
   - `OF-2B-01`, `OF-2C-01`, Deepgram account plan rate confirmation, and Startup Cartesia credit balance check remain open ([remaining_operator_inputs.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4d-step-2h/remaining_operator_inputs.md)).

Stopped cleanly after Step 2H audit and evidence delivery.

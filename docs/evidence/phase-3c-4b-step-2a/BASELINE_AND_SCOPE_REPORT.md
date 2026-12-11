# Phase 3C.4B Step 2A: Baseline & Scope Report

**Date:** `2026-11-28`  
**Phase:** `3C.4B` — **Step 2A** (Offline Sandbox Readiness Preparation, Zero-Network, Zero-Spend)  
**Authorization Posture:** Strictly preparatory offline work; zero live provider API calls, zero spend, zero Step 2B execution.

---

## 1. Baseline Prior to Step 2A Edits

1. **Prior Step 2 Evidence Inspected:**
   - [PREFLIGHT_AND_AUTHORIZATION_REPORT.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4b-step-2/PREFLIGHT_AND_AUTHORIZATION_REPORT.md)
   - [PHASE_3C_4B_STEP_2_DECISION_REPORT.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4b-step-2/PHASE_3C_4B_STEP_2_DECISION_REPORT.md)
   - [SECURITY_REVIEW.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4b-step-2/SECURITY_REVIEW.md)
   - [OPEN_FINDINGS.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4b-step-2/OPEN_FINDINGS.md)
2. **Pre-Existing Tracked Working-Tree Modifications (Preserved Untouched):**
   - `.env.example`
   - `docs/architecture/overview.md`
   - `docs/architecture/technology-decisions.md`
   - `docs/architecture/threat-model.md`
3. **Live Execution Environment Flags at Start & End:**
   - `REAL_PROVIDER_BENCHMARKS_ENABLED`: unset (`false`)
   - `NEXUS_PHASE3C4B_LIVE_AUTHORIZED`: unset (`false`)
   - `SandboxGuardrailConfig.allow_live_execution`: `False`

---

## 2. Step 2A Scope & Files Changed

- **Modified:**
  - [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py) — Added `MISSING_MODEL_CONFIG`, `INVALID_MODEL_CONFIG`, `MOCK_FALLBACK_PROHIBITED`; extended `validate_credential_mode_preflight` (`NEXUS_SANDBOX_<PROVIDER>_API_KEY`, non-prod `<PROVIDER>_API_KEY`, `central_vault_presence`); added `compute_deepgram_max_request_cost_usd`, `compute_openrouter_max_request_cost_usd`, `build_verified_sandbox_pricing`, `VerifiedPricingBundle`, `validate_openrouter_model_config`, `OpenRouterModelConfigResult`, `evaluate_sandbox_readiness`, `SandboxReadinessReport`.
  - [\_\_init\_\_.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/__init__.py) — Exported the new Step 2A readiness, pricing, and OpenRouter model config helpers cleanly.
- **Created:**
  - [test_phase3c4b_step2a_readiness.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4b_step2a_readiness.py) — 7 offline deterministic readiness, pricing, OpenRouter contract/reasoning, triple-lock, and external-network-blocking tests.
- **Unchanged / Protected:** Zero edits to Phase 3B (`src/core/*`, `src/speech/*`, `src/telephony/*`, `src/web/*`) or Phase 3C.4A baseline tests.

---

## 3. Classification Summary

- **Implemented and locally tested:** Pricing bound evaluators (`deepgram`, `openrouter`), fail-closed `UNKNOWN_PROVIDER_PRICE` blocking (`cartesia`, `elevenlabs`), OpenRouter control-plane validation & `reasoning_details`/tool-call preservation tests, `CENTRAL` vs `TENANT` isolation tests, triple-lock and offline readiness evaluator.
- **Missing or blocked (for live Step 2B):** All 4 `CENTRAL` provider credentials, Cartesia & ElevenLabs tier pricing rates, explicit OpenRouter model selection/control-plane config, and live execution flags.
- **Not authorized:** Live provider network requests, live billing, PSTN calls, staging/production changes.

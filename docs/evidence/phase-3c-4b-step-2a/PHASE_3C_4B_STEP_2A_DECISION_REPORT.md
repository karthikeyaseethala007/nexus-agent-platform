# Phase 3C.4B Step 2A Decision Report: Offline Sandbox Readiness Preparation

**Project:** Nexus Agent Platform  
**Phase:** `3C.4B` — **Step 2A** (`CENTRAL` Sandbox Readiness Preparation — Zero-Network, Zero-Spend)  
**Date:** `2026-11-28`

---

## 1. Overall Decision

**DECISION: PARTIAL PASS (Engineering Guardrails Verified Offline; Live Step 2B Remains BLOCKED Pending Credentials, TTS Plan Tiers & Explicit OpenRouter Model Selection)**

Per §9 acceptance rules (*"If any required provider is blocked, report PARTIAL PASS or BLOCKED. Do not manufacture a complete PASS"*):
- **Offline Guardrails, Validation Logic, Network Isolation & Tests:** **IMPLEMENTED AND LOCALLY TESTED (`64/64` passing, `0` failed, `0` external network calls, `$0.00` spend)**.
- **Live Sandbox Qualification Readiness (`evaluate_sandbox_readiness`):** **`BLOCKED`** due to missing out-of-band `CENTRAL` credentials, plan-tier-dependent Cartesia/ElevenLabs pricing (`UNKNOWN_PROVIDER_PRICE`), and intentionally unset runtime OpenRouter model selection (`MISSING_MODEL_CONFIG`).

---

## 2. Status Matrix Across Epistemic Categories

| Capability / Component | Classification | Summary |
| :--- | :---: | :--- |
| Deepgram STT `nova-3` EN PAYG pricing bound (`$0.038501` @ 300s) | Implemented & locally tested *(not externally verified on invoice)* | Formula + fail-closed checks (`compute_deepgram_max_request_cost_usd`) tested offline. |
| OpenRouter catalogued model pricing bound (`openai/gpt-4o-mini` `$0.019815` / `$0.029031`) | Implemented & locally tested *(configured selection missing)* | Formula & `PricingCatalogue` checks tested offline; blocked at runtime until `model_id` selected. |
| Cartesia `sonic-3` & ElevenLabs `eleven_turbo_v2_5` unit pricing | **Missing or blocked** (`UNKNOWN_PROVIDER_PRICE`) | Intentionally kept blocked rather than inferring rates across workspace subscription tiers. |
| `CENTRAL` credentials (`deepgram`, `cartesia`, `elevenlabs`, `openrouter`) | **Missing or blocked** (`CREDENTIAL_SOURCE_UNCONFIGURED`) | Zero live keys configured; non-fallback from tenant DB rows verified offline. |
| OpenRouter runtime model selection (`control_model_configs`) | **Missing or blocked** (`MISSING_MODEL_CONFIG`) | Validation code (`validate_openrouter_model_config`) implemented & tested; `control_model_configs` left unset to avoid silent model substitution. |
| Live provider calls & Step 2B | **Not tested / Not authorized** | Triple lock remains disabled; zero external requests executed. |

---

## 3. Exact Next Prerequisite Before Step 2B

Provision out-of-band (never pasted into chat):
1. Dedicated non-production `CENTRAL` API keys for all four providers (`deepgram`, `cartesia`, `elevenlabs`, `openrouter`),
2. Exact Cartesia and ElevenLabs workspace plan/overage unit rates for those sandbox accounts so verified pricing bounds can replace `UNKNOWN_PROVIDER_PRICE`,
3. Explicit operator selection of an approved catalogued OpenRouter model (e.g., `openai/gpt-4o-mini` for voice turns) seeded into `control_model_configs`, and
4. Explicit separate authorization to activate the Step 2B live-execution triple lock.

# Phase 3C.4B Step 2: Preflight & Authorization Report

**Date:** `2026-11-27`  
**Selected Credential Mode:** `CENTRAL`  
**Preflight Outcome:** **FAIL-CLOSED STOP PRIOR TO LIVE DISPATCH**  
**Live Outbound Provider Calls Executed:** `0` (`$0.00` spent)

---

## 1. Preflight Gate Results (§4 Checklist)

| # | Preflight Requirement | Outcome | Observed Evidence |
| :---: | :--- | :---: | :--- |
| 1 | Working tree & protected Phase 3B / Phase 3C.4A hashes | **PASS** | All files in `poc/voice-agent/src/{core,speech,telephony,web}/*.py` and [test_phase3c4a_local_sfu_qualification.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4a_local_sfu_qualification.py) (`6d081796c05089bcb212f7fdaea9fb66b301b19c4547a25c722be11096f3d5f6`) match baseline SHA-256 hashes identically. |
| 2 | Phase 3C.4B Step 1 guardrails & prior regressions intact | **PASS** | `pytest` across all 8 suites passed `57/57` in `5.15s` (`20/20` in [test_phase3c4b_step1_guardrails.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4b_step1_guardrails.py)). |
| 3 | Explicit `CENTRAL` credential mode confirmation | **PASS** | `CENTRAL` mode enforced with zero silent fallback to `TENANT`. |
| 4 | Required CENTRAL sandbox credentials configured (`DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENROUTER_API_KEY`) | **FAIL** | All four providers failed preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`) across environment variables, `.env*` files, macOS Keychain service labels, and PostgreSQL `__nexus_central__` rows. |
| 5 | Provider identity and endpoint configuration | **PARTIAL** | Endpoints defined on adapters (`DeepgramStreamingSTT`, `CartesiaStreamingTTS`, `ElevenLabsStreamingTTS`, `OpenRouterAdapter`), while `OPENROUTER_MODEL` / `OPENROUTER_DEFAULT_MODEL` env vars and `control_model_configs` rows (`0`) are unconfigured for Step 2. |
| 6 | Live provider pricing known & supported by reservation controller | **FAIL** | `SandboxGuardrailController(config=SandboxGuardrailConfig())` failed closed (`UNKNOWN_PROVIDER_PRICE`) for `deepgram`, `cartesia`, `elevenlabs`, and `openrouter`. [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) has zero speech pricing entries for `deepgram`, `cartesia`, or `elevenlabs`. |
| 7 | Request, prompt, session, concurrency, duration, USD 50.00 limits verified | **PASS** | `SandboxGuardrailConfig` defaults enforced (`max_spend_usd=50.0`, `max_prompts=50`, `max_sessions=10`, `max_concurrent_sessions=2`, `max_requests=100`, `max_duration_sec=300.0`). |
| 8 | Live execution triple lock (`REAL_PROVIDER_BENCHMARKS_ENABLED`, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED`, `allow_live_execution`) | **LOCKED CLOSED** | Both environment flags unset (`REAL=unset`, `AUTH=unset`); `assert_live_execution_authorized` returned `LIVE_EXECUTION_DISABLED`. Intentionally kept disabled after preflight failures. |
| 9 | No production endpoint, production credential, or carrier/PSTN destination | **PASS** | Zero production credentials found or used; zero PSTN/carrier calls executed. |

---

## 2. Fail-Closed Enforcement Output

Observed verbatim from `validate_credential_mode_preflight`, `assert_live_execution_authorized`, and `SandboxGuardrailController`:
- `PREFLIGHT deepgram: BLOCKED code=CREDENTIAL_SOURCE_UNCONFIGURED`
- `PREFLIGHT cartesia: BLOCKED code=CREDENTIAL_SOURCE_UNCONFIGURED`
- `PREFLIGHT elevenlabs: BLOCKED code=CREDENTIAL_SOURCE_UNCONFIGURED`
- `PREFLIGHT openrouter: BLOCKED code=CREDENTIAL_SOURCE_UNCONFIGURED`
- `TRIPLE_LOCK: BLOCKED code=LIVE_EXECUTION_DISABLED`
- `PRICING deepgram/cartesia/elevenlabs/openrouter: BLOCKED code=UNKNOWN_PROVIDER_PRICE`

Because §4 states *"If any preflight check fails, do not dispatch a live request"* and §9 mandates stopping immediately on missing sandbox credentials or unknown provider prices, Steps 5–6 live provider executions did **not** start.

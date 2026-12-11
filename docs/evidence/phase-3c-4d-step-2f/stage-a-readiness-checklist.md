# Phase 3C.4D Step 2F: Stage A Zero-Network Preflight Readiness Checklist

**Date:** `2026-11-28`  
**Stage A Readiness Result:** **`NOT_READY`** *(Stage A was **not** executed; live locks remain disabled)*

---

## 1. Stage A Prerequisite Checklist (§8)

| # | Stage A Prerequisite | Current Status | Verification Basis | Blocking Step? |
| :---: | :--- | :---: | :--- | :---: |
| 1 | TTS provider selected (`Cartesia` or `ElevenLabs`) | **NOT MET (`PENDING`)** | `TTS_PROVIDER_DECISION=PENDING` | **Yes** |
| 2 | TTS voice ID available for selected sandbox provider | **NOT MET (`PENDING`)** | Only legacy mock/example IDs in `config.example.json` | **Yes** |
| 3 | Verified workspace-tier USD rate registered for selected TTS | **NOT MET (`PENDING`)** | `UNKNOWN_PROVIDER_PRICE` (`qualification_guardrails.py:670-696`) | **Yes** |
| 4 | Positive numeric `max_request_cost_usd` configured | **NOT MET (`PENDING`)** | `SandboxGuardrailConfig.max_request_cost_usd = None` | **Yes** |
| 5 | Non-production `CENTRAL` OpenRouter credential metadata present | **NOT MET** | `NO_MATCHING_ENV_VARS_SET`; isolated sandbox DB/KMS unattached | **Yes** |
| 6 | OpenRouter model configuration bound to `openai/gpt-4o-mini` | **NOT MET (Runtime)** | Verified in code/catalogue, sandbox `control_model_configs` DB unconfigured here | **Yes** |
| 7 | Deepgram sandbox credential variable name configured (`NEXUS_SANDBOX_DEEPGRAM_API_KEY`) | **NOT MET** | Key name absent from environment (`NO_MATCHING_ENV_VARS_SET`) | **Yes** |
| 8 | Selected TTS sandbox credential variable name configured (`NEXUS_SANDBOX_{CARTESIA|ELEVENLABS}_API_KEY`) | **NOT MET** | Both key names absent from environment (`NO_MATCHING_ENV_VARS_SET`) | **Yes** |
| 9 | Phase 3C adapters selected exclusively (Phase 3B excluded) | **MET (Architecture)** | Step 2E wired exclusively in `src/voice_engine/*` | No |
| 10 | `ExecutionMode.LIVE_ONLY` configured for future live qualification | **MET (Design/Policy)** | Enforced in `ModelManager`, `GuardedOpenRouterRuntime`, `require_live_only=True` | No |
| 11 | No mock adapters in future live configuration | **MET (Guardrail)** | Enforced by `validate_openrouter_model_config` & `_assert_qualification_transports` | No |
| 12 | `OF-2D-01` remains resolved | **MET** | Verified across all 15 invariants & `133 / 133` offline tests | No |
| 13 | All three live locks remain disabled | **MET** | `allow_live_execution=False`, both env flags unset | No |
| 14 | Zero external network calls during Stage A preparation | **MET** | `ws_real_dials=0`, `http_real_sends=0` | No |

Because prerequisites **1–8** remain unmet / pending operator action, **Stage A Preflight Readiness = `NOT_READY`**.

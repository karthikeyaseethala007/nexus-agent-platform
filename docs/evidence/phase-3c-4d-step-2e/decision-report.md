# Phase 3C.4D Step 2E Decision Report (`OF-2D-01` Remediation)

**Project:** Nexus Agent Platform  
**Phase:** `3C.4D Step 2E` — `OF-2D-01` Live Worker Guardrail Remediation  
**Date:** `2026-11-28`

---

## 1. Remediation Verdict

* **Finding `OF-2D-01` Status:** **`RESOLVED` (Offline Code & Connector-Boundary Enforcement Complete)**
* **Phase 3C.4D Overall Live Readiness Status:** **`PENDING_OPERATOR_DECISIONS`** *(NEVER `AUTHORIZED_FOR_LIVE_EXECUTION`)*

All Phase 3C `src/voice_engine/*` live STT, TTS, and LLM network entry points (`DeepgramStreamingSTT`, `CartesiaStreamingTTS`, `ElevenLabsStreamingTTS`, `default_websocket_connector`, `GuardedOpenRouterRuntime`, `GuardedOpenRouterAdapter`, `run_tts_qualification_benchmark`, and `LiveKitVoiceEngineWorkerSession`) now enforce:
1. Shared `SandboxGuardrailController` authorization (`allow_live_execution=True` + dual env flags + numeric `max_request_cost_usd` + pricing check + `$50.00` global cap) before any dial/request.
2. Unforgeable, tenant/provider/operation-bound, single-use `LiveConnectionPermit` verification at the connector boundary (`0` invocations when bypassed, expired, settled, consumed, or cross-tenant).
3. Dispatch-state-aware settlement (`FAILED_BEFORE_DISPATCH` release strictly before dispatch; conservative `TIMEOUT`/`CANCELLED`/`AMBIGUOUS` retention post-dispatch; idempotent settlement and clean resource teardown).

---

## 2. Remaining Operator Decisions & Preconditions Before Stage A / Stage B

The codebase guardrails for `OF-2D-01` and `OF-2C-04` are resolved, while the Step 2D operator items remain open pending operator input outside Antigravity:
1. `OF-2B-01`: Non-production `CENTRAL` credentials unprovisioned (`NO_MATCHING_ENV_VARS_SET`).
2. `OF-2C-03`: Decision A (`Cartesia` vs `ElevenLabs` + workspace tier USD rate) and Decision B (`max_request_cost_usd`) remain `PENDING`.
3. `OF-2C-01`: Operator wiring of PostgreSQL `__nexus_central__` + `control_model_configs` (`openai/gpt-4o-mini`, `CENTRAL`) and `NEXUS_SANDBOX_*` speech env names.
4. Legacy protected Phase 3B `src/speech/*` adapters (`OF-2C-02`) and `OF-2B-02` (`qwen/qwen3-235b-a22b`) remain excluded from Step 3.

Stopped cleanly after Step 2E remediation and verification; Stage A, Stage B, and Step 3 live execution were **not** started.

# Phase 3C.4D Step 2D: Operator Decision Sheet

**Project:** Nexus Agent Platform  
**Phase:** `3C.4D Step 2D` — Operator Decision & Provisioning Readiness  
**Baseline:** [Phase 3C.4D Step 2C Evidence](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4d-step-2c/PHASE_3C_4D_STEP_2C_DECISION_REPORT.md)  
**Date:** `2026-11-28`  
**Overall Step 2D Readiness Decision:** **`PENDING_OPERATOR_DECISIONS`** *(NOT authorized for live execution)*

---

## 1. Decision A — TTS Provider Selection

`TTS_PROVIDER_DECISION=PENDING`

No single TTS provider has been selected by the operator for the initial sandbox. Both candidates are evaluated below strictly from repository inspection and Step 2B/2C evidence:

| Dimension | Cartesia | ElevenLabs |
| :--- | :--- | :--- |
| **Phase 3C Adapter & Module** | `CartesiaStreamingTTS` & `CartesiaIncrementalTTSSession` ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py)) | `ElevenLabsStreamingTTS` & `ElevenLabsIncrementalTTSSession` ([elevenlabs_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py)) |
| **Required Non-Secret Config Fields** | `engine_id="cartesia-sonic3"`, `model_id="sonic-3"`, `api_version="2024-06-10"`, `native_sample_rate=24000` (supported `8000/16000/24000/48000`), `voice_id`, `language`, `target_encoding="pcm_s16le"`, `target_sample_rate`, `max_concurrent_streams=8`, `connect_timeout_sec=5.0`, `close_timeout_sec=2.0`, `api_key_env` | `engine_id="elevenlabs-turbo-v2_5"`, `model_id="eleven_turbo_v2_5"`, `native_sample_rate=24000` (supported `16000/24000`), `voice_id`, `target_encoding="pcm_s16le"`, `target_sample_rate` (`output_format=pcm_<rate>`), `max_concurrent_streams=8`, `connect_timeout_sec=5.0`, `close_timeout_sec=2.0`, `api_key_env` |
| **Credential Resolver & Configurable Env Field** | `resolve_provider_api_key(explicit_key=..., env_var=self.api_key_env, provider_name="cartesia")` ([provider_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/provider_adapters.py#L167-L179)); constructor `api_key_env` defaults to `"CARTESIA_API_KEY"` — set `api_key_env="NEXUS_SANDBOX_CARTESIA_API_KEY"` for isolated sandbox | `resolve_provider_api_key(explicit_key=..., env_var=self.api_key_env, provider_name="elevenlabs")`; constructor `api_key_env` defaults to `"ELEVENLABS_API_KEY"` — set `api_key_env="NEXUS_SANDBOX_ELEVENLABS_API_KEY"` for isolated sandbox |
| **Incremental WS Protocol Support** | **Implemented in code:** `open_incremental_session()` sends `context_id` + `continue: true` chunks, `continue: false` end, and upstream `{"context_id": ..., "cancel": true}` on barge-in | **Implemented in code:** `open_incremental_session()` sends BOS `" "`, clause `{"text": clause + " ", "try_trigger_generation": true}`, EOS `{"text": ""}`, and WS `.close()` on barge-in (`supports_mid_stream_cancel=False`) |
| **Test Coverage Provenance** | **Injected / offline WebSocket ONLY** (`test_cartesia_single_connection_incremental_session_and_cancel` in Step 2A). **Real provider protocol compatibility is UNVERIFIED.** | **Injected / offline WebSocket ONLY** (`test_elevenlabs_single_connection_incremental_session_and_cancel` in Step 2A). **Real provider protocol compatibility is UNVERIFIED.** |
| **Live-Qualified Status** | **NO (`0` live calls)** | **NO (`0` live calls)** |
| **Pricing Dimensions for Reservation & Settlement** | Input text characters (`MAX_TTS_TEXT_CHARS=4096`) at `1 credit/char`, mapped to USD via sandbox workspace subscription/overage tier rate | Input text characters (`MAX_TTS_TEXT_CHARS=4096`) at `0.5 credits/char` (`eleven_turbo_v2_5`), mapped to USD via sandbox plan/overage tier rate |
| **Missing Info Preventing Defensible Ceiling** | Dedicated sandbox tier USD rate (e.g., Pro vs Scale overage rate) + non-production sandbox key + selected `voice_id` availability | Dedicated sandbox workspace plan tier USD rate + non-production sandbox key + selected `voice_id` availability |

---

## 2. Decision B — Per-Request Cost Ceiling (`max_request_cost_usd`)

`MAX_REQUEST_COST_USD=PENDING`

No numeric ceiling has been supplied by the operator. `SandboxGuardrailConfig.max_request_cost_usd` ([qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L219)) and `OpenRouterBudgetPolicy.max_request_cost_usd` ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L93)) remain `None` (no silent default; fail closed with `INVALID_BUDGET_CONFIG`).

### Pre-Dispatch Enforcement & Interaction Analysis
* **Aggregate Global Cap (`max_spend_usd = $50.00` USD):** Enforced atomically under threading lock in `SandboxGuardrailController.reserve_request()` (`_confirmed_provider_spend_usd + _estimated_reserved_usd + _retained_ambiguous_usd + est_cost <= max_spend_usd + 1e-9`). Lower caps allowed; `> $50.00` fails validation.
* **Request / Prompt / Session / Concurrency / Duration Caps:** `max_requests` (`100` default; Step 3 single-session bounded), `max_prompts` (`50`), `max_sessions` (`10` default -> **`1`** proposed), `max_concurrent_sessions` (`2` default -> **`1`** proposed), `max_duration_sec` (`300.0s` monotonic check).
* **OpenRouter Tokens & Unknowns:** Pre-dispatch `validate_and_estimate_openrouter_request` rejects `est_cost > ceiling_usd` **before** reserving, clamps prompts against `standard_input_token_limit` (`128,000` context for `gpt-4o-mini` / `gpt-4o`), requires `max_tokens > 0`, bills `reasoning_tokens` once and `cached_tokens` at `$0.075/1M` (`gpt-4o-mini`), and in `reconcile_openrouter_cost()` raises `UNKNOWN_PROVIDER_PRICE` whenever `(cache_write_tokens or 0) > 0` hits `cache_write_usd_per_m=None` — settling as `SettlementStatus.UNKNOWN` and **retaining** the full reservation permanently in `_retained_ambiguous_usd`.
* **STT (Deepgram `nova-3`) & TTS (Cartesia / ElevenLabs):**
  * Deepgram `nova-3` EN PAYG (`$0.0077/min`) yields verified max cost `$0.038501 USD` for `max_stream_duration_sec=300.0` (`compute_deepgram_max_request_cost_usd`).
  * Selected TTS (`MAX_TTS_TEXT_CHARS=4096`) lacks a verified tier rate (`UNKNOWN_PROVIDER_PRICE`), so `SandboxGuardrailController.reserve_request` fails closed unless a verified tier rate or bounded explicit estimate `<= max_request_cost_usd` is configured.
* **Reservation Settlement Outcomes:** `CONFIRMED` swaps `estimated_reserved_usd` for `confirmed_provider_spend_usd`; `FAILED_BEFORE_DISPATCH` releases hold cleanly (`$0`); `TIMEOUT`, `CANCELLED`, `FAILED_NETWORK`, and `AMBIGUOUS`/`UNKNOWN` move the estimate into `_retained_ambiguous_usd` (never treated as `$0.00`).

---

## 3. Non-Secret Provider Configuration & Credential-Resolution Matrix

> [!IMPORTANT]
> Step 3 MUST use ONLY the Phase 3C `src/voice_engine/*` adapters below. Legacy `src/speech/*` adapters (`OF-2C-02`) are unapproved for live qualification.

| Provider | Phase 3C Adapter Class & Module | Credential Resolver Function | Sandbox Var / Store Reference | Fails Closed / Scrubbed? | Notes / Mismatch Resolution (`OF-2C-01`) |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **OpenRouter** | `GuardedOpenRouterRuntime` + `GuardedOpenRouterAdapter` ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L1139-L1358)) | `ModelManager.resolve_credential_with_mode` -> `_central_openrouter_key_resolver()` OR `PostgresModelRepository.get_central_openrouter_credential()` | Vault row: `tenant_credentials(tenant_id='__nexus_central__', provider='openrouter')`; out-of-band bootstrap var: `NEXUS_BOOTSTRAP_OPENROUTER_CENTRAL_API_KEY` | Yes (`CredentialModeError`, `scrub_sensitive_string`, `to_safe_audit_dict`) | **Setting `OPENROUTER_API_KEY` alone does NOT satisfy runtime `ModelManager`!** Must seed `__nexus_central__` DB vault + `control_agents`/`control_model_configs` rows OR pass explicit `central_openrouter_key_resolver`. |
| **Deepgram** | `DeepgramStreamingSTT` ([deepgram_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py#L46-L163)) | `resolve_provider_api_key(explicit_key=..., env_var=self.api_key_env, provider_name="deepgram")` | Pass `api_key_env="NEXUS_SANDBOX_DEEPGRAM_API_KEY"` (adapter default is `DEEPGRAM_API_KEY`) | Yes (`SpeechUnauthorizedError`, `normalize_provider_error`) | Preflight accepts `NEXUS_SANDBOX_DEEPGRAM_API_KEY`; constructor must explicitly set `api_key_env="NEXUS_SANDBOX_DEEPGRAM_API_KEY"`. |
| **Cartesia** | `CartesiaStreamingTTS` ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py#L51-L82)) | `resolve_provider_api_key(explicit_key=..., env_var=self.api_key_env, provider_name="cartesia")` | Pass `api_key_env="NEXUS_SANDBOX_CARTESIA_API_KEY"` (adapter default is `CARTESIA_API_KEY`) | Yes (`SpeechUnauthorizedError`, `normalize_provider_error`, `X-API-Key` header) | Requires tier USD rate (`OF-2C-03`) + explicit `api_key_env="NEXUS_SANDBOX_CARTESIA_API_KEY"`. |
| **ElevenLabs** | `ElevenLabsStreamingTTS` ([elevenlabs_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py#L52-L76)) | `resolve_provider_api_key(explicit_key=..., env_var=self.api_key_env, provider_name="elevenlabs")` | Pass `api_key_env="NEXUS_SANDBOX_ELEVENLABS_API_KEY"` (adapter default is `ELEVENLABS_API_KEY`) | Yes (`SpeechUnauthorizedError`, `normalize_provider_error`, `xi-api-key` header) | Requires tier USD rate (`OF-2C-03`) + explicit `api_key_env="NEXUS_SANDBOX_ELEVENLABS_API_KEY"`. |

---

## 4. OpenRouter Model Scope & Pricing Evidence

- **Fixed Initial Candidate:** **`openai/gpt-4o-mini`** (`128,000` context, `16,384` max out; OpenRouter docs verified `2026-11-28`: Input `$0.15/1M`, Output `$0.60/1M`, Cache Read `$0.075/1M`; Cache Write `None`/`NOT_PUBLISHED` — fail closed to `UNKNOWN` if `cache_write_tokens > 0`). Not live-qualified or voice-certified.
- **Disabled Fallback:** **`openai/gpt-4o`** (`$2.50/$10.00/$1.25`, `cache_write=None`). Disabled unless separately authorized.
- **Excluded Models:** **`qwen/qwen3-235b-a22b`** (multi-provider price ambiguity `OF-2B-02`) and **`openai/gpt-6.2-astra-pro`** (`is_voice_certified=False`, `OF-3C4B-02`).

---

## 5. Reservation Sequence Verification & Open Findings Register

### Sequence Audit (Requirement §7)
Required sequence (10 steps): `(1) Validate auth -> (2) Validate provider/non-secret config -> (3) Validate model/pricing -> (4) Validate caps -> (5) Reserve shared LIVE budget -> (6) Open STT/LLM/TTS -> (7) Run synthetic session -> (8) Settle/retain UNKNOWN -> (9) Close WS & tasks -> (10) Disable temporary locks & verify teardown`.

**Observed Code Defect Recorded (`OF-2D-01` — Open Blocker for Stage B):**
- `GuardedOpenRouterRuntime.execute_stream()` and `benchmark_runner.run_tts_qualification_benchmark()` reserve BEFORE opening HTTP/WSS.
- **However**, `LiveKitVoiceEngineWorkerSession.start()` (`livekit_worker_integration.py:339`) calls `self.stt.open_stream(...)` and `_execute_streaming_voice_turn()` (`livekit_worker_integration.py:947`) calls `self.tts.open_incremental_session(...)` **without** holding `SandboxGuardrailController` or calling `reserve_request(..., LIVE)` before dialing, and `default_websocket_connector()` checks only the 2 env flags (not `allow_live_execution` or active reservation). A dedicated Step 3 harness MUST reserve for STT and TTS in `SandboxGuardrailController` prior to step (6), OR adapter/worker enforcement must be added under separate remediation approval before Stage B.

### Finding Register

| Finding ID | Current Status | Severity | Summary & Evidence | Blocks Step 3? | Blocks Multi-Tenant SaaS? |
| :--- | :---: | :---: | :--- | :---: | :---: |
| **`OF-2B-01`** | **OPEN** | Blocker | Zero provider credentials provisioned on host (`NO_MATCHING_ENV_VARS_SET`). | **Yes** | **Yes** |
| **`OF-2B-02`** | **OPEN** | Blocker (Qwen only) | `qwen/qwen3-235b-a22b` route & pricing ambiguous (`AMBIGUOUS`). Excluded from Step 3. | **No** *(excluded)* | **Yes** *(Qwen routing)* |
| **`OF-2B-03`** | **OPEN** *(Safety Invariant)* | Active Guard | `cache_write_usd_per_m=None` fails closed (`UNKNOWN` settlement + retained reservation). | **No** | **No** |
| **`OF-2B-04`** | **OPEN** | Architectural Gap | Speech `TENANT` BYOK DB KMS vault incomplete (`provider_adapters.py` uses env/arg). Non-blocking for single-tenant `CENTRAL` sandbox. | **No** | **Yes** |
| **`OF-2B-05`** | **RESOLVED** *(Regression Preserved)* | Closed | Unknown cache-write/cache-read settlement + `GuardedOpenRouterAdapter` `LIVE` transport check verified (`79/79` tests). | **No** | **No** |
| **`OF-2C-01`** | **OPEN** | Prerequisite | Runtime (`__nexus_central__` DB / `{PROV}_API_KEY`) vs preflight (`NEXUS_SANDBOX_*`) wiring mismatch verified. | **Yes** | **No** |
| **`OF-2C-02`** | **OPEN** | Safety Constraint | Legacy `src/speech/*` lacks `scrub_sensitive_string` (`deepgram_stt.py:95`, `elevenlabs_tts.py:74`); forbidden for Step 3 live path. | **Yes** *(scope)* | **Yes** |
| **`OF-2C-03`** | **OPEN** | Blocker | TTS workspace-tier USD rate (`cartesia`/`elevenlabs`) and `max_request_cost_usd` (`None`) unresolved (`qualification_guardrails.py:219,670-696`). | **Yes** | **Yes** |
| **`OF-2C-04`** | **OPEN** | Control Constraint | Shared guardrail reservation must execute prior to any STT/TTS WS dial (`benchmark_runner.py` complies; `livekit_worker_integration.py` does not enforce natively). | **Yes** *(see `OF-2D-01`)* | **No** |
| **`OF-2D-01`** | **OPEN** | **Blocker (Step 3 Live Wiring)** | `LiveKitVoiceEngineWorkerSession.start` (`open_stream`) & `_execute_streaming_voice_turn` (`open_incremental_session`) can open live STT/TTS WS before a shared `SandboxGuardrailController.reserve_request(..., LIVE)` succeeds (`livekit_worker_integration.py:339,947`; `default_websocket_connector` does not verify `allow_live_execution` or reservation). | **Yes** | **No** |
| **`OF-3C4B-02`** | **OPEN** *(Policy Intact)* | Exclusion | `openai/gpt-6.2-astra-pro` remains `is_voice_certified=False`, excluded from voice qualification. | **No** | **No** |

---

## 6. Actions Required Outside Antigravity (Operator)

1. Choose **exactly one** TTS provider (`Cartesia` or `ElevenLabs`) and identify its sandbox `voice_id` and published workspace-tier USD rate.
2. Specify an explicit numeric USD value for **`max_request_cost_usd`** (preserving global `max_spend_usd <= 50.0`).
3. Create dedicated, capped, non-production sandbox API keys in each selected provider dashboard (`OpenRouter`, `Deepgram`, and `Cartesia` or `ElevenLabs`).
4. In an isolated non-production DB/KMS + env host (`NEXUS_ENV=sandbox` / `local`, never prod/staging):
   - Bootstrap OpenRouter key out-of-band into PostgreSQL `__nexus_central__` (via `NEXUS_BOOTSTRAP_OPENROUTER_CENTRAL_API_KEY` then immediately `unset`), and populate `control_agents` + `control_model_configs` for the sandbox tenant with `model_id="openai/gpt-4o-mini"` and `credential_mode="CENTRAL"` (keeping `openai/gpt-4o-mini` gated from prod deployment).
   - Export **`NEXUS_SANDBOX_DEEPGRAM_API_KEY`** and **`NEXUS_SANDBOX_CARTESIA_API_KEY`** (or **`NEXUS_SANDBOX_ELEVENLABS_API_KEY`**) in the isolated sandbox runner process only (never printed, committed, or pasted into prompts).
5. Approve the Stage B remediation or Step 3 harness wrapper that enforces `SandboxGuardrailController.reserve_request(..., LIVE)` before opening `DeepgramStreamingSTT` or selected TTS WebSockets (`OF-2D-01`).

---

## 7. Preconditions for Stage A Preflight vs Separate Stage B Live Test

### Future Stage A Preflight Preconditions (Zero Network Calls)
- `TTS_PROVIDER_DECISION` resolved (`Cartesia` or `ElevenLabs`) + verified tier USD pricing registered.
- `max_request_cost_usd` explicitly set to a finite positive USD value `<= max_spend_usd <= 50.0`.
- Dedicated non-prod `CENTRAL` credentials configured (`validate_credential_mode_preflight` returns `passed=True`, `network_calls_attempted=0`).
- `ModelManager` configured in `ExecutionMode.LIVE_ONLY`, zero mock adapters, `openai/gpt-4o-mini` bound in `control_model_configs(credential_mode='CENTRAL')`.
- Triple live lock still **DISABLED** (`allow_live_execution=False`, env flags unset).

### Additional Preconditions for Separately Authorized Stage B Live Qualification
- Resolution of `OF-2D-01` (verified harness or code gate ensuring steps 1–5 complete cleanly BEFORE step 6 opens any live STT/LLM/TTS socket).
- Explicit signed Stage B operator authorization specifying environment, providers, `openai/gpt-4o-mini`, `sessions=1`, `max_concurrent_sessions=1`, `max_duration_sec <= 300`, `max_request_cost_usd`, `max_spend_usd <= 50.0`, synthetic PCM16 `16kHz` mono `<= 300s`, TTS `<= 4096 chars`, test purpose, operator identity, and timestamp.
- Immediate post-test lock deactivation (`allow_live_execution=False`, unset env flags), socket/task teardown check, and sandbox key revocation/rotation.

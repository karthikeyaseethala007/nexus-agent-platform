# Implementation Report
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**Phase:** 3C.4D Step 2I  
**Mode:** Offline implementation and testing only  
**Live execution:** NOT enabled  
**Credentials accessed:** None

---

## 1. Files Modified

### 1a. `poc/voice-agent/src/voice_engine/qualification_guardrails.py`

**Why modified:** Central guardrail module; Step 2H identified missing Cartesia credit budget controls and `SandboxBudgetProfile` structure.

**What was added:**

| Addition | Type | Purpose |
|----------|------|---------|
| `CARTESIA_STARTUP_PLAN_NAME` | constant | Plan identifier |
| `CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD` | constant | \$45 modeling baseline |
| `CARTESIA_STARTUP_INCLUDED_CREDITS` | constant | 1M credits/month |
| `CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS` | constant | \$45/M modeling |
| `CARTESIA_CREDITS_PER_CHAR` | constant | 1 credit per char |
| `CARTESIA_DEFAULT_MAX_CHARS_PER_TURN` | constant | 4096 |
| `CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION` | constant | 81920 |
| `CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION` | constant | 20 |
| `DEFAULT_OPENROUTER_SANDBOX_MODEL` | constant | `openai/gpt-4o-mini` |
| `DEFAULT_OPENROUTER_SANDBOX_INPUT_TOKENS` | constant | 4000 |
| `DEFAULT_OPENROUTER_SANDBOX_OUTPUT_TOKENS` | constant | 1024 |
| `DEFAULT_DEEPGRAM_SANDBOX_MAX_DURATION_SEC` | constant | 300.0 |
| `PROPOSED_SANDBOX_MAX_REQUEST_COST_USD` | constant | 0.21 |
| `PROPOSED_SANDBOX_MAX_SPEND_USD` | constant | 4.13 |
| `UNKNOWN_CREDIT_BALANCE` | error code | Fail-closed for unknown balance in live mode |
| `INSUFFICIENT_CREDITS` | error code | Known balance insufficient |
| `TTS_TURN_CHAR_LIMIT_EXCEEDED` | error code | Per-turn character cap exceeded |
| `TTS_SESSION_CHAR_LIMIT_EXCEEDED` | error code | Session character cap exceeded |
| `TTS_TURN_LIMIT_EXCEEDED` | error code | Turn count exceeded |
| `CartesiaCreditBudgetConfig` | Pydantic model | Budget configuration for one session |
| `CartesiaTurnReservation` | dataclass | Per-turn reservation record |
| `CartesiaSessionCreditTracker` | class | Thread-safe per-(tenant, session) credit tracker |
| `_ACTIVE_CARTESIA_TRACKER` | ContextVar | Propagates tracker to nested TTS calls |
| `get_active_cartesia_tracker()` | function | Reads ContextVar |
| `bind_cartesia_session_tracker()` | context manager | Sets and restores ContextVar |
| `SandboxBudgetProfile` | Pydantic model | Single validated operator-defined budget profile |
| `create_proposed_sandbox_budget_profile()` | function | Constructs the Phase 2H proposed profile |
| `SandboxGuardrailController.configure_cartesia_session_budget()` | method | Registers tracker |
| `SandboxGuardrailController.get_cartesia_session_budget()` | method | Retrieves tracker |
| `self._cartesia_sessions` | dict field | Storage for registered trackers |

**What was NOT changed:**
- No existing `reserve_request()`, `settle_reservation()`, `snapshot()` logic modified.
- `SandboxGuardrailConfig` structure unchanged.
- All Phase 3B/3C existing guardrail behaviour preserved.

---

### 1b. `poc/voice-agent/src/voice_engine/openrouter_accounting.py`

**Why modified:** Step 2H identified missing output token cap enforcement and absent `create_gpt4o_mini_sandbox_policy()` factory.

**What was added:**

| Addition | Purpose |
|----------|---------|
| `OpenRouterBudgetPolicy.max_output_tokens` | Explicit per-request output token ceiling |
| `create_gpt4o_mini_sandbox_policy()` | Returns pre-configured policy for GPT-4o-mini sandbox |
| `extract_openrouter_raw_usage(..., max_output_tokens)` | Post-response output cap validation |
| `OpenRouterSSEUsageAccumulator.__init__(max_output_tokens)` | Propagates output cap into SSE accumulator |
| `validate_and_estimate_openrouter_request()` output cap check | Pre-dispatch rejection when request exceeds output cap |
| `GuardedOpenRouterRuntime` output cap propagation | Passes `max_output_tokens` to both chat and stream paths |

**What was NOT changed:**
- No `OpenRouterAdapter` (protected, `src/core/model_adapters.py`) modifications.
- No `ModelManager` (protected) modifications.
- Existing SSE parsing, reasoning accounting, idempotent settlement logic unchanged.

---

### 1c. `poc/voice-agent/src/voice_engine/cartesia_adapter.py`

**Why modified:** Needs to call the new credit tracker at the correct enforcement points (before WS connect, before send).

**What was added:**

| Addition | Purpose |
|----------|---------|
| `CartesiaStreamingTTS.__init__` `max_chars_per_turn` param | Configurable per-turn cap |
| `CartesiaStreamingTTS.__init__` `credit_tracker` param | Injected tracker for direct-inject tests |
| `CartesiaStreamingTTS._resolve_session_tracker()` | Tracker resolution: ContextVar → injection → controller lookup |
| `CartesiaStreamingTTS._effective_max_chars_per_turn()` | Returns tracker's cap or init param |
| `synthesize_stream()` turn reservation before connect | Enforces cap and reserves turn BEFORE WS connect |
| `synthesize_stream()` cancel/ambiguous finalization | Records outcome on exception |
| `open_incremental_session()` turn reservation before connect | Reserves turn BEFORE WS connect |
| `CartesiaIncrementalTTSSession` `credit_tracker` and `turn_reservation` params | Accept tracker for `send_text()` enforcement |
| `CartesiaIncrementalTTSSession.send_text()` consume_chars | Atomically enforces per-turn AND session caps BEFORE send |

**What was NOT changed:**
- `poc/voice-agent/src/speech/cartesia_tts.py` (protected) — UNCHANGED.
- WebSocket protocol, audio encoding, response parsing unchanged.

---

### 1d. `poc/voice-agent/src/voice_engine/livekit_worker_integration.py`

**Why modified:** Worker session must wire the `SandboxBudgetProfile` into the `CartesiaSessionCreditTracker` and bind it to the ContextVar for TTS calls.

**What was added:**

| Addition | Purpose |
|----------|---------|
| `WorkerSessionSpec.sandbox_budget_profile` | Optional profile for budget enforcement |
| `WorkerSessionSpec.cartesia_verified_remaining_credits` | Operator-provided credit balance |
| `LiveKitVoiceEngineWorkerSession.__init__` tracker wiring | Creates tracker from profile, registers with controller |
| `_execute_voice_turn()` context binding | `bind_cartesia_session_tracker()` around `synthesize_stream()` |
| `_execute_streaming_voice_turn()` context binding | `bind_cartesia_session_tracker()` around `open_incremental_session()` |

---

## 2. Files NOT Modified (Protected)

| File | Protection level | Status |
|------|-----------------|--------|
| `poc/voice-agent/src/core/model_adapters.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/core/model_manager.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/core/pricing_catalogue.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/core/model_persistence.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/core/livekit_worker.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/core/livekit_agent.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/core/egress_gate.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/core/session.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/speech/deepgram_stt.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/speech/cartesia_tts.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/speech/elevenlabs_tts.py` | Phase 3B protected | ✅ Unchanged |
| `poc/voice-agent/src/voice_engine/livekit_bridge.py` | Phase 3C.4E frozen | ✅ Unchanged |
| `tests/test_phase3c4a_local_sfu_qualification.py` | Phase 3C.4A frozen | ✅ Unchanged |
| `tests/test_phase3c4e_barge_in_race.py` | Phase 3C.4E frozen | ✅ Unchanged |
| `LICENSE` | Never modify | ✅ Unchanged |
| `.env*` | Never modify | ✅ Unchanged |

---

## 3. Test File Added

`tests/test_phase3c4d_step2i_budget_enforcement.py` — 30 required tests (1–30) + 4 bonus tests (B1–B4). All 34 passed. See `test_and_safety_report.md`.

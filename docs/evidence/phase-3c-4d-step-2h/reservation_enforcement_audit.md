# Phase 3C.4D Step 2H: Request & Session Reservation Enforcement Audit

**Date:** `2026-11-28`  
**Inspected Modules:** `qualification_guardrails.py`, `openrouter_accounting.py`, `provider_adapters.py`, `cartesia_adapter.py`, `deepgram_adapter.py`, `livekit_worker_integration.py` (Zero edits made).

---

## 1. Granularity & USD `0.21` Scope Verification

| Check Item | Current Enforcement Behavior | Verified? | Exact Missing Enforcement Point (If Any) |
| :--- | :--- | :---: | :--- |
| **`max_request_cost_usd = 0.21` unit** | Enforced per individual reservation (`reserve_request` & `issue_live_connection_permit` & `validate_and_estimate_openrouter_request`). Covers one `stt_session` (`$0.038501`), one `llm_stream` (`$0.001215`), or one `tts_incremental_session` (`$0.184321`). | **Yes** | Currently unset (`None`) in code defaults (`INVALID_BUDGET_CONFIG` fail-closed). |
| **STT session reservation separate** | `LiveKitVoiceEngineWorkerSession.start()` issues `stt_session` (`is_prompt=False`) BEFORE `self.stt.open_stream(...)`. | **Yes** | None (covered by Step 2E). |
| **LLM & TTS turn reservations both accounted** | `_execute_streaming_voice_turn` / `_invoke_llm` reserves LLM via `GuardedOpenRouterRuntime` (`llm_stream`/`llm_chat`, `is_prompt=True`); `_issue_tts_turn_permit` reserves TTS (`tts_incremental_session`/`tts_stream`, `is_prompt=False`) BEFORE TTS WS connect. | **Yes** *(for single-shot cap)* | **Gap 1:** Cartesia rate (`$45/1M`) is NOT in `build_verified_sandbox_pricing` / `PricingCatalogue`, so `tts_pricing_usd_per_request=None` raises `UNKNOWN_PROVIDER_PRICE`. **Gap 2:** Cumulative `4096` TTS chars across clauses unguarded (see `cumulative_tts_limit_audit.md`). |
| **Retries & reconnects require fresh permits** | Single-use `LiveConnectionPermit.consumed=True` + settled check rejects retries/reconnects (`test_12`, `test_13`). | **Yes** | None. |
| **Cancellation & ambiguous retain exposure** | Post-dispatch cancel/timeout/`AMBIGUOUS` settles permanently into `_retained_ambiguous_usd`. | **Yes** | None. |
| **Global USD `50.00` cap unchanged** | `DEFAULT_SANDBOX_MAX_SPEND_USD = 50.0` enforced in `SandboxGuardrailConfig._validate_limits`. | **Yes** | None. |
| **Tenant, provider, operation, session binding** | `validate_and_consume_live_permit` verifies `tenant_id`, `provider`, `operation`, active reservation, expiry, and controller `_mint_secret` (`test_08`, `test_14`). | **Yes** | None. |
| **20-turn & `$4.13` session limits enforced** | **NOT ENFORCED BY DEFAULTS.** | **NO (Gap)** | **1)** `SandboxGuardrailConfig` defaults (`max_requests=100`, `max_prompts=50`, `max_sessions=10`, `max_concurrent_sessions=2`, `max_spend_usd=50.0`) do NOT enforce `41` requests, `20` prompts/TTS turns, `1` session, or `$4.13` unless explicitly passed. **2)** Even with `max_spend_usd=4.13`, `max_requests=100`, `41`-request ceiling vs TTS turn retries is unguarded: up to 22 TTS turns fit inside `$4.13`. **3)** No session-wide `81,920`-character TTS counter exists. **4)** `OpenRouterBudgetPolicy.standard_input_token_limit` defaults to `272,000` instead of `4,000`. |

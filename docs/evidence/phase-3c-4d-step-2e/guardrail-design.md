# Phase 3C.4D Step 2E: Live Guardrail & Reservation Design

**Date:** `2026-11-28`  
**Target Invariant:** *No live provider network connection may be opened before successful authorization, live-mode validation, and shared budget reservation.*

---

## 1. Centralized Single-Controller Design

Reuses the existing `SandboxGuardrailController` ([qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L254-L470)) and `SandboxGuardrailConfig` with zero secondary budget controllers or override booleans:

1. **Per-Request Ceiling Enforcement on `LIVE` (`reserve_request`):** Rejects unset/non-finite/zero `SandboxGuardrailConfig.max_request_cost_usd` (`INVALID_BUDGET_CONFIG`) and `est_cost > max_request_cost_usd` (`BUDGET_CAP_EXCEEDED`), alongside `assert_live_execution_authorized` (triple lock: `allow_live_execution=True` + `REAL_PROVIDER_BENCHMARKS_ENABLED=true` + `NEXUS_PHASE3C4B_LIVE_AUTHORIZED=true`), `UNKNOWN_PROVIDER_PRICE`, and the atomic USD `50.00` global ceiling.
2. **Unforgeable Single-Use `LiveConnectionPermit`:** Minted strictly inside `issue_live_connection_permit(...)` with a 128-bit `_mint_secret` registered in `controller._permits`, bound to exact `(tenant_id, session_id, provider, operation, transport_mode, reservation_id, expires_at_monotonic)`. Caller-supplied booleans cannot substitute.
3. **Connector-Boundary Atomicity (`validate_and_consume_live_permit`):** Inside controller lock BEFORE any dial/HTTP send:
   - Authenticates permit reference + `_mint_secret` (`LIVE_EXECUTION_DISABLED` on forgery).
   - Verifies exact `provider`, non-default `tenant_id`, and `operation` (blocks cross-tenant and cross-operation reuse).
   - Rejects `cancelled`, `settled`, `consumed` (`INVALID_BUDGET_CONFIG` — blocks retry/reconnect reuse), or expired (`DURATION_CAP_EXCEEDED`).
   - Re-verifies active reservation status (`"RESERVED"`) and triple live lock + numeric ceiling.
   - Atomically marks `permit.consumed = True`.
4. **Verified Dispatch Tracking (`dispatched` flag):** `mark_live_permit_dispatched` flips `dispatched = True` at the point of calling the network connector / HTTP transport:
   - Failure/cancel **before** `dispatched` (`not permit.dispatched`) -> `FAILED_BEFORE_DISPATCH` releases reservation cleanly.
   - Once `dispatched == True` -> timeout, cancellation, barge-in, or ambiguous errors settle as `TIMEOUT` / `CANCELLED` / `AMBIGUOUS` (retaining reservation against `$50.00` cap, refusing any forced `FAILED_BEFORE_DISPATCH` release).
   - `settle_live_permit` is idempotent and emits immutable non-secret `GuardrailAuditEvent`s (`scrub_sensitive_string`).
5. **Reservation Granularity:**
   - **STT (`DeepgramStreamingSTT`):** Session-level reservation (`stt_session`, bounded `<= 300s`, `$0.0077/min` = `$0.038501` cap), settled in `shutdown()` based on actual bounded session duration (or retained on failure).
   - **TTS (`CartesiaStreamingTTS`, `ElevenLabsStreamingTTS`):** Turn-level reservation (`tts_incremental_session` / `tts_stream`, fails closed on `UNKNOWN_PROVIDER_PRICE` if operator tier USD rate is absent).
   - **LLM (`GuardedOpenRouterRuntime`):** Turn-level prompt reservation (`llm_stream` / `llm_chat`, bounded prompt/output/request-ceiling checks).

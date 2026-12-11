# Phase 3C.4B Step 1: Spending & Request Guardrails Report

**Date:** `2026-11-27`  
**Status:** Verified atomically under concurrent thread-pool execution (`57/57` tests passing)

---

## 1. Configurable Ceilings (`SandboxGuardrailConfig`)

Defined in [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py):

- `currency`: Must equal `"USD"` (any non-USD currency is rejected fail-closed).
- `max_spend_usd`: Defaults to `DEFAULT_SANDBOX_MAX_SPEND_USD = 50.0`. Lower positive finite values are allowed; `<= 0.0`, `NaN`/`Inf`, or `> 50.0` are rejected at config validation time. *(Note: `50.0 USD` is the hard default cap for future authorized qualification and does NOT authorize live spend in Step 1.)*
- `max_requests`: Positive integer cap (`ge=1`, default `100`).
- `max_prompts`: Positive integer cap (`ge=1`, default `50`).
- `max_sessions`: Positive integer cap (`ge=1`, default `10`).
- `max_concurrent_sessions`: Positive integer cap (`<= max_sessions`, default `2`).
- `max_duration_sec`: Positive finite wall-clock ceiling (`default 300.0`).
- `allow_live_execution`: Defaults to `False`.

---

## 2. Atomic Reservation, Pricing & Conservative Settlement (`SandboxGuardrailController`)

1. **Unknown Pricing Fails Closed:** `_resolve_estimated_cost` requires an explicit positive finite per-request price (`UNKNOWN_PROVIDER_PRICE`); missing pricing is never coerced to `$0.00`.
2. **Thread-Safe Atomic Pre-Dispatch Reservation:** `reserve_request(...)` acquires `self._lock` and simultaneously enforces duration, `max_requests`, `max_prompts`, and `confirmed_provider_spend_usd + estimated_reserved_usd + retained_ambiguous_usd + est_cost <= max_spend_usd` before any dispatch occurs. Tested with 20 concurrent calls via `ThreadPoolExecutor(max_workers=12)` against `$1.00` cap at `$0.30/req` (`3` admitted = `$0.90`, `17` rejected with `BUDGET_CAP_EXCEEDED`).
3. **Conservative Ambiguous Settlement (`settle_reservation`):**
   - `CONFIRMED`: Converts estimated hold to settled cost (`confirmed_provider_spend_usd` in controller ledger; reported separately in `benchmark_runner.py` as `simulated_estimated_spend_usd` for `MOCK`/`INJECTED` runs and `confirmed_provider_spend_usd` strictly for `LIVE` runs).
   - `FAILED_BEFORE_DISPATCH`: Safely releases the reservation back into remaining budget.
   - `TIMEOUT`, `CANCELLED`, `FAILED_NETWORK`, `AMBIGUOUS` (and non-finite/negative confirmed cost): Retains the reservation amount inside `retained_ambiguous_usd` so uncertain calls can never overrun the ceiling.
4. **Session & Concurrency Slots:** `acquire_session_slot` / `release_session_slot` enforce both `max_concurrent_sessions` and cumulative `max_sessions`.

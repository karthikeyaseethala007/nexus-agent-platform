# Phase 3C.4C: Additive Guarded Wrapper Feasibility Report

**Date:** `2026-11-28`

---

## 1. Feasibility Conclusion

An **additive guarded implementation** under [openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py) is **feasible and implemented cleanly** with **zero edits** to protected Phase 3B files (`model_adapters.py`, `model_manager.py`, `pricing_catalogue.py`, `model_persistence.py`, `livekit_worker.py`, `livekit_agent.py`, `egress_gate.py`, `src/speech/*`, `src/telephony/*`, `src/web/*`), **without bypassing `ModelManager` governance or credential resolution**.

### Why It Works Cleanly on Guarded Paths
1. `OpenRouterAdapter.__init__` already accepts `http_transport` and `http_client`. `GuardedOpenRouterAdapter(OpenRouterAdapter)` wraps that transport in `_InterceptingAsyncTransport`, capturing raw JSON responses and raw SSE byte streams via async `ContextVar` (`_ACTIVE_CAPTURE`) prior to `OpenRouterAdapter` field normalization.
2. `GuardedOpenRouterRuntime` delegates model catalog lookup, `resolve_model_id`, `ExecutionMode.LIVE_ONLY` checks, mock prohibition, `validate_request_governance(...)`, and `resolve_credential_with_mode(...)` directly to `ModelManager`.
3. `GuardedOpenRouterRuntime` runs deterministic pre-dispatch prompt (`<= 272,000`), output (`max_tokens`), explicit per-request ceiling (`max_request_cost_usd`), and atomic `SandboxGuardrailController` USD 50 reservation before dispatch, and performs idempotent reasoning + cache-write inclusive settlement into `OpenRouterSettlementLedger` keyed by `(tenant_id, request_id)`.

---

## 2. Documented Protected Core Boundaries (Unguarded Direct Callers)

Because protected Phase 3B files were kept unmodified (`BLOCKED` from modification under §1 & §7):
- Any **direct unguarded call** bypassing `GuardedOpenRouterRuntime` and invoking protected `ModelManager.execute_chat_with_fallback(...)` or `ModelManager.execute_stream(...)` directly still hits protected 4-field `TokenUsage`, omits `cache_write_tokens` (`$10/1M`), writes `$0.00` on missing non-stream usage into `model_usage_ledger` (`ON CONFLICT DO NOTHING`), and lacks streaming settlement.
- Accordingly:
  - `GuardedOpenRouterRuntime` + `GuardedOpenRouterAdapter` resolve `UNBOUNDED_REASONING_COST` when an explicit `max_request_cost_usd` ceiling is configured (`evaluate_sandbox_readiness(..., guarded_openrouter_accounting=True, guardrail_config=SandboxGuardrailConfig(max_request_cost_usd=...))`).
  - Default `evaluate_sandbox_readiness(...)` (unmodified adapter path) continues failing closed with `UNBOUNDED_REASONING_COST`.

---

## 3. Minimal Proposed Protected-Contract Change (If Core `ModelManager` Direct Calls Are Ever Authorized Later)

If future Phase 3B core authorization is granted to make direct `ModelManager.execute_chat_with_fallback` / `execute_stream` calls natively reasoning/cache-write authoritative without needing `GuardedOpenRouterRuntime`, the smallest backward-compatible diff would be:
1. Add `reasoning_tokens: Optional[int] = None` and `cache_write_tokens: Optional[int] = None` with `None` defaults to `TokenUsage` (`model_manager.py`).
2. Populate those fields in `OpenRouterAdapter.normalize_response` and `normalize_stream_chunk` (`model_adapters.py`).
3. Pass `cache_write_tokens` + `context_length_tier` into `ModelManager.calculate_cost` (`model_manager.py`), reject negative/contradictory/missing billable usage instead of recording `$0.00`, and add `reasoning_tokens`, `cache_write_tokens`, `settlement_status` columns via idempotent `ALTER TABLE model_usage_ledger ADD COLUMN IF NOT EXISTS ...`.

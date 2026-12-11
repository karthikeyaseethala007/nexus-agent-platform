# Phase 3C.4C: Runtime Settlement & Idempotency Report

**Date:** `2026-11-28`

---

## 1. Settlement Lifecycle (`OpenRouterSettlementLedger`)

| Outcome | Trigger Condition | `OpenRouterSettlementRecord.status` | `SandboxGuardrailController` Transition |
| :--- | :--- | :--- | :--- |
| Pre-dispatch rejection | `>272k` prompt, missing `max_request_cost_usd`, cost over ceiling, bad `max_tokens`/`reasoning_effort`, missing credential, or model substitution | `REJECTED_PRE_DISPATCH` | No reservation created (`$0.00` spend, `0` requests dispatched) |
| Authoritative valid usage (non-stream or SSE) | `extract_openrouter_raw_usage(...).is_valid == True` and pricing tier verified | `SETTLED` | `settle_reservation(..., outcome=ReservationOutcome.CONFIRMED, confirmed_provider_cost_usd=actual)` once |
| Incomplete / missing / malformed / contradictory / aborted | `usage` missing or `{}` or `0/0/0`, contradictory `total_tokens` or cache sums, invalid JSON SSE, conflict, missing terminal SSE usage, or transport exception | `UNKNOWN` | `settle_reservation(..., outcome=ReservationOutcome.AMBIGUOUS)` retains pre-dispatch estimate in `_retained_ambiguous_usd` (`confirmed_cost_usd=None`, never `$0.00`) |

---

## 2. Idempotency Contract `(tenant_id, request_id)`

- `OpenRouterSettlementLedger` indexes finalized records by `(tenant_id, request_id)`.
- Calling `finalize_settlement` more than once with the same `(tenant_id, request_id)` returns the already-recorded `OpenRouterSettlementRecord` **without** modifying `SandboxGuardrailController` balances (zero double-charging, zero overwriting).
- Concurrent calls across different tenants using the same `request_id` (`tenant-a` vs `tenant-b`) settle independently in strict isolation.
- Calling `execute_chat` or `execute_stream` again with an already `SETTLED` `(tenant_id, request_id)` fails closed before dispatching another upstream request.

---

## 3. Protected `model_usage_ledger` Boundary

Direct unguarded callers of protected `ModelManager.execute_chat_with_fallback(...)` still write the legacy 4-field `model_usage_ledger` schema (`prompt_tokens`, `cached_tokens`, `completion_tokens`, `total_tokens`, `cost_usd` with `ON CONFLICT DO NOTHING`) untouched per Phase 3B file protection. Authoritative Phase 3C.4C OpenRouter settlement is recorded in `OpenRouterSettlementLedger` + `SandboxGuardrailController`.

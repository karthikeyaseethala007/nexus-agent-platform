# Phase 3C.4D Step 2B: Accounting & Cost Guardrails Verification

**Date:** `2026-11-28`

---

## 1. Verified Accounting Checklist ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py))

| # | Control Verified | Enforcement Detail | Offline Test Coverage |
| :---: | :--- | :--- | :--- |
| 1 | Reasoning tokens billed once | `extract_openrouter_raw_usage` disambiguates `total_tokens == p+c` vs `p+c+r`, preventing double counting and under-counting. | `3C.4C test_01`, `test_02`; `3C.4D Step 2B test_02` |
| 2 | Cache read & cache write captured | Extracted from raw JSON & SSE `prompt_tokens_details` before protected normalization strips fields. | `3C.4C test_03`, `test_04`; `Step 2B test_01` |
| 3 | Missing vs zero usage distinction | Preserves `None` vs `0`; rejects missing/empty/`0-0-0` usage (`is_valid=False`). | `3C.4C test_09`, `test_11`; `Step 2B test_02` |
| 4 | Incomplete/cancelled -> `UNKNOWN` | `execute_stream` `finally` settles missing/cancelled/aborted SSE (`GeneratorExit`/`CancelledError`) via `ReservationOutcome.AMBIGUOUS`, retaining budget in `_retained_ambiguous_usd` (never `$0.00`). | `3C.4C test_06`, `test_07`, `test_08`; `Step 2A`; `Step 2B test_01` |
| 5 | Idempotent settlement | `OpenRouterSettlementLedger` keys by `(tenant_id, request_id)`; duplicate finalization returns existing record without double-charging `SandboxGuardrailController`. | `3C.4C test_17`; `Step 2B test_02` |
| 6 | Atomic request reservations | `SandboxGuardrailController.reserve_request` uses threading lock before dispatch (`_estimated_reserved_usd` + `_retained_ambiguous_usd` + `_confirmed_provider_spend_usd`). | `3C.4C test_16`; `Step 2B test_03` |
| 7 | Explicit fail-closed per-request ceiling | `SandboxGuardrailConfig.max_request_cost_usd` defaults to `None`; unset or invalid fails closed (`INVALID_BUDGET_CONFIG`); worst-case above ceiling rejects before dispatch. | `3C.4C test_13`, `test_14`; `Step 2B test_03` |
| 8 | Global USD 50 cap | `DEFAULT_SANDBOX_MAX_SPEND_USD = 50.0` enforced across concurrent requests (`BUDGET_CAP_EXCEEDED`). | `3C.4B Step 1`; `3C.4C test_16`; `Step 2B test_03` |
| 9 | Prompt (`<=272k`) & output bounds | Rejects `prompt > 272,000`, invalid `max_tokens`, bad `reasoning_effort`, and overflowing `reasoning_max_tokens`. | `3C.4C test_12`, `test_15` |
| 10 | **Step 2B Hardening:** Unknown pricing fails closed | Added explicit fail-closed check in `reconcile_openrouter_cost`: if upstream reports `cache_write_tokens > 0` or `cached_tokens > 0` while `PricingCatalogue` rate is `None`, raises `UNKNOWN_PROVIDER_PRICE` and settles as `UNKNOWN` retaining reservation (never mis-bidding `$0.00` or falling back to standard input). | `Step 2B test_01` |

**Scope Caution (§3):** Passing offline accounting tests verifies code behavior on synthetic payloads ONLY — production readiness still requires live sandbox qualification and resolution of unguarded legacy `ModelManager.execute_chat_with_fallback` callers.

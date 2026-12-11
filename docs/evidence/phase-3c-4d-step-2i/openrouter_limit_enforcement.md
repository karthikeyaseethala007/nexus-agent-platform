# OpenRouter Limit Enforcement
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**File modified:** `poc/voice-agent/src/voice_engine/openrouter_accounting.py`  
**Transport mode:** Offline / MOCK only (all live locks disabled)

---

## 1. `OpenRouterBudgetPolicy` Changes

Added field:
- `max_output_tokens: Optional[int] = None` — explicit per-request output token ceiling

When `max_output_tokens` is set, all three validation paths enforce it:

| Validation path | Location | Mechanism |
|----------------|----------|-----------|
| Pre-dispatch | `validate_and_estimate_openrouter_request()` | Rejects if `request.max_tokens > pol.max_output_tokens`; also rejects if `effective_max_out > pol.max_output_tokens` |
| Post-response | `extract_openrouter_raw_usage()` | Returns `is_valid=False` if `billable_output_tokens > max_output_tokens` |
| SSE accumulator | `OpenRouterSSEUsageAccumulator.feed_payload()` | Passes `max_output_tokens` to `extract_openrouter_raw_usage` on each payload |

---

## 2. `create_gpt4o_mini_sandbox_policy()` Factory

Returns a frozen `OpenRouterBudgetPolicy` configured for sandbox qualification:

```python
OpenRouterBudgetPolicy(
    standard_input_token_limit=4000,
    max_output_tokens=1024,
    require_live_only=False,
    require_explicit_output_cap=True,
    allow_model_substitution=False,
)
```

- `allow_model_substitution=False` — no silent model fallback
- `require_explicit_output_cap=True` — requests without `max_tokens` are rejected
- `max_output_tokens=1024` — hard ceiling on completion tokens

---

## 3. `extract_openrouter_raw_usage()` Changes

Added optional parameter: `max_output_tokens: Optional[int] = None`

If set and `result.billable_output_tokens > max_output_tokens`, the function returns a result with `is_valid=False` and a validation error message including the offending count. This prevents any downstream cost reconciliation from treating an over-limit response as valid.

---

## 4. `OpenRouterSSEUsageAccumulator` Changes

Constructor now accepts `max_output_tokens: Optional[int] = None` and stores it as `self._max_output_tokens`. It passes this value to `extract_openrouter_raw_usage` during `feed_payload()`.

Incomplete/aborted streams are marked via `mark_stream_aborted()` and `resolve_final_usage()` returns `is_valid=False`, retaining the `AMBIGUOUS` pre-dispatch reservation.

---

## 5. `GuardedOpenRouterRuntime` Changes

Both `execute_chat()` and `execute_stream()` now pass `max_output_tokens=self.policy.max_output_tokens` to the usage extraction layer, ensuring the policy ceiling is propagated into every usage validation call.

---

## 6. Cache-Write Fail-Closed Behaviour

The pricing catalogue entry for `openai/gpt-4o-mini` has `cache_write_usd_per_m=None` (unknown). If a response reports `cache_write_tokens > 0`, `reconcile_openrouter_cost()` raises `UNKNOWN_PROVIDER_PRICE` rather than silently treating the cost as zero.

This is confirmed by `test_20_missing_cache_write_pricing_fails_closed` (PASS).

---

## 7. Input Token Limit Enforcement

Pre-dispatch: `validate_and_estimate_openrouter_request()` checks `pol.standard_input_token_limit` is a positive integer and rejects requests where `estimated_prompt_tokens > pol.standard_input_token_limit`.

Post-response: `extract_openrouter_raw_usage()` rejects if `prompt_tokens > max_standard_prompt_tokens`.

The sandbox policy sets `standard_input_token_limit=4000` (confirmed by `test_18_input_above_4000_tokens_rejected`).

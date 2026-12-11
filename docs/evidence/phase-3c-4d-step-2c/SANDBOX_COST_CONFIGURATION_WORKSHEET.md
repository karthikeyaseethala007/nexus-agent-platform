# Phase 3C.4D Step 2C: Sandbox Cost Configuration Worksheet

**Date:** `2026-11-28`  
**References:** [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L207-L445), [openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L86-L102,L1231-L1331)

---

## 1. Cost & Capacity Control Parameters

| Parameter | Config / Policy Location | Current Repo Default | Hard Upper / Fail-Closed Rule | Step 2C Status / Operator Action Required |
| :--- | :--- | :---: | :--- | :--- |
| **`max_request_cost_usd`** | `SandboxGuardrailConfig.max_request_cost_usd` & `OpenRouterBudgetPolicy.max_request_cost_usd` | **`None`** *(UNSET)* | **Fails closed (`INVALID_BUDGET_CONFIG`)** whenever `None`, `<=0`, non-finite, or `> max_spend_usd`. Never defaults silently. | **OPERATOR MUST CHOOSE NUMERIC VALUE** (preserved `None` in Step 2C) |
| **`max_spend_usd`** | `SandboxGuardrailConfig.max_spend_usd` | **`50.0` (`USD`)** | `DEFAULT_SANDBOX_MAX_SPEND_USD = 50.0` (`USD` only). Lower values permitted; `> 50.0` rejected by validator. | Preserved at `<= 50.0 USD` unless separately approved |
| **Max Prompt Tokens** | `OpenRouterBudgetPolicy.standard_input_token_limit` | `272,000` (clamped by `model_meta.context_window = 128,000` for `gpt-4o-mini`/`gpt-4o` in `compute_openrouter_max_request_cost_usd`, though `validate_and_estimate_openrouter_request` uses `estimate_prompt_tokens_conservative <= standard_input_token_limit`) | Prompts `> standard_input_token_limit` fail closed pre-dispatch (`UNKNOWN_PROVIDER_PRICE`). | For `gpt-4o-mini` / `gpt-4o`, set policy `standard_input_token_limit <= 128000` (tight single-session cap recommended) |
| **Max Output Tokens** | `ChatRequest.max_tokens` (`require_explicit_output_cap=True`) | Required positive `int` (`WorkerSessionSpec.llm_max_tokens = 1024`) | `<= 0` or `> model_meta.max_output_tokens` (`16,384`) fails closed (`INVALID_BUDGET_CONFIG`). | Operator approves explicit Step 3 per-turn cap (e.g. `<= 1024` / `<= 512`) |
| **Reasoning Token Constraints** | `OpenRouterBudgetPolicy.reasoning_max_tokens` & `reasoning_tokens_included_in_max_tokens` | `None` / `True` | `gpt-4o-mini` & `gpt-4o` have `supports_reasoning_effort=False` -> passing any `reasoning_effort` raises `INVALID_MODEL_CONFIG`. For reasoning models, if `reasoning_tokens_included_in_max_tokens=False`, adds `max_tokens + r_max <= model_meta.max_output_tokens`. | Not applicable to `gpt-4o-mini` unless model changes (`supports_reasoning_effort=False`) |
| **Max Concurrent Sessions** | `SandboxGuardrailConfig.max_concurrent_sessions` | **`2`** | `>= 1` and `<= max_sessions`. Enforced atomically in `acquire_session_slot()`. | Proposed Step 3 initial override: **`1`** (single isolated session) |
| **Max Total Sessions** | `SandboxGuardrailConfig.max_sessions` | **`10`** | `>= 1`. Enforced atomically in `acquire_session_slot()`. | Proposed Step 3 initial override: **`1`** (single isolated session) |
| **Max Session / Run Duration** | `SandboxGuardrailConfig.max_duration_sec` | **`300.0` seconds** | `> 0.0` finite; monotonic check on `acquire_session_slot()` and every `reserve_request()`. | Preserved `<= 300.0s` (or tighter Step 3 bound chosen by operator) |
| **Max Number of Requests** | `SandboxGuardrailConfig.max_requests` | **`100`** | `>= 1`. Checked atomically before dispatch (`REQUEST_CAP_EXCEEDED`). | Operator confirms tighter cap (e.g. bounded LLM + STT + TTS turns) |
| **Max Number of Prompts** | `SandboxGuardrailConfig.max_prompts` | **`50`** | `>= 1`. Incremented atomically for `is_prompt=True` (`PROMPT_CAP_EXCEEDED`). | Operator confirms tighter cap for single-session Step 3 |
| **UNKNOWN Settlement Behavior** | `OpenRouterSettlementLedger.finalize_*` & `SandboxGuardrailController.settle_reservation` | **`ReservationOutcome.AMBIGUOUS` -> `SettlementStatus.UNKNOWN`** | Missing usage, `0-0-0`, aborted/cancelled SSE, conflicting SSE usage, `cache_write_tokens > 0` with `None` rate, or non-finite actuals NEVER settle as `$0.00` — settled as `UNKNOWN`. | Active & verified offline (`test_phase3c4d_step2b_readiness.py`) |
| **Reservation Release & Retention** | `SandboxGuardrailController._reservations`, `_estimated_reserved_usd`, `_retained_ambiguous_usd`, `_confirmed_provider_spend_usd` | Pre-dispatch hold -> atomic reconcile | On `CONFIRMED`: `_estimated_reserved_usd -= est`, `_confirmed_provider_spend_usd += actual`. On `FAILED_BEFORE_DISPATCH`: reservation released cleanly (`+0` confirmed). On `TIMEOUT`/`CANCELLED`/`FAILED_NETWORK`/`AMBIGUOUS`: `_retained_ambiguous_usd += est` (**retained permanently against USD 50 cap**). | Active & verified offline |

---

## 2. Worst-Case Request Cost Formula & Global USD 50 Cap Interaction

### Exact Calculation Implemented in Code (`openrouter_accounting.py:1299-1315`)
1. Conservative prompt estimate:
   `est_prompt = max(explicit_prompt_tokens, ceil(utf8_bytes(messages + tools) / 3) + 4 * len(messages))`
2. Effective output upper bound (`effective_max_out`):
   `request.max_tokens` (or `max(max_tokens, r_max)` / `max_tokens + r_max` if `reasoning_max_tokens` is configured).
3. Conservative input rate (`in_rate`):
   `cache_write_usd_per_m or standard_input_usd_per_m` when `include_cache_write_worst_case=True` (for `gpt-4o-mini`, `cache_write_usd_per_m` is `None`, so `in_rate = $0.15/1M`).
4. Worst-case USD estimate:
   $$\text{est\_cost} = \text{round}\!\left(\frac{\text{est\_prompt}}{1{,}000{,}000} \cdot \text{in\_rate} + \frac{\text{effective\_max\_out}}{1{,}000{,}000} \cdot \text{out\_rate} + 10^{-6},\ 6\right)$$
5. Pre-dispatch double gate:
   * Rejects immediately if `est_cost > max_request_cost_usd + 1e-9` (**before reserving**).
   * Atomically checks `_confirmed_provider_spend_usd + _estimated_reserved_usd + _retained_ambiguous_usd + est_cost <= max_spend_usd + 1e-9` (**default USD 50.00**); rejects with `BUDGET_CAP_EXCEEDED` otherwise.

### Illustrative Reference Examples (Zero Setting Presumed — Operator Decides)
* Example only for `openai/gpt-4o-mini` (`$0.15` in / `$0.60` out) at `est_prompt = 4,000` tokens, `max_tokens = 1,024`:
  `est_cost = round((4000/1e6)*0.15 + (1024/1e6)*0.60 + 1e-6, 6) = $0.001215 USD`.
* **STT/TTS Bounds Note (`OF-2C-03`):** Deepgram `nova-3` EN PAYG worst-case for 300s is verified as `$0.038501 USD` (`compute_deepgram_max_request_cost_usd`). Cartesia (`sonic-3`) and ElevenLabs (`eleven_turbo_v2_5`) lack workspace-tier USD rates in `build_verified_sandbox_pricing` and currently fail closed (`UNKNOWN_PROVIDER_PRICE`) until operator-verified rates are supplied.

> [!CAUTION]
> `SandboxGuardrailConfig.max_request_cost_usd` remains **`None`** (`unset`, fail-closed). Do not choose or hardcode a numeric ceiling without explicit operator approval.

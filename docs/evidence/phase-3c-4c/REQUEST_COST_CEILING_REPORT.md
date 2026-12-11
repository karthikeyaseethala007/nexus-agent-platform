# Phase 3C.4C: Pre-Dispatch Request Cost Ceiling & Prompt Bound Report

**Date:** `2026-11-28`

---

## 1. Enforced Pre-Dispatch Bounds (`validate_and_estimate_openrouter_request`)

Every request routed through `GuardedOpenRouterRuntime` must clear **all** of the following checks **before** a budget slot is reserved or HTTP transport is touched:

1. **Prompt Token Clamping (`<= 272,000`):**  
   Uses `estimate_prompt_tokens_conservative` (`max(explicit_prompt_tokens, UTF8_bytes / 3 + framing_overhead)`). Requests exceeding `272,000` prompt tokens fail closed with `GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE` and `0` transport dispatches.
2. **Explicit Output & Reasoning Token Caps:**  
   - `request.max_tokens` must be a positive integer `<= model_meta.max_output_tokens` (`128,000` for `openai/gpt-6.2-astra-pro`).
   - Optional `OpenRouterBudgetPolicy.reasoning_max_tokens` must satisfy `[1, model_meta.max_output_tokens]`; when `reasoning_tokens_included_in_max_tokens=False`, `request.max_tokens + reasoning_max_tokens <= model_meta.max_output_tokens` is also enforced.
   - `request.reasoning_effort`, when supplied, must be in `{"minimal", "low", "medium", "high", "xhigh"}` and supported by `model_meta.supports_reasoning_effort`.
3. **Explicit Configured Per-Request Cost Ceiling (No Invented Default):**  
   Reads `policy.max_request_cost_usd` or `SandboxGuardrailConfig.max_request_cost_usd`. Because no per-request ceiling exists anywhere in `config_schema.py` or `agent_config.py`, `SandboxGuardrailConfig.max_request_cost_usd` defaults strictly to `None`. If unset, non-finite, or `<= 0`, pre-dispatch validation **fails closed** (`GuardrailErrorCode.INVALID_BUDGET_CONFIG`) rather than inventing an arbitrary ceiling.
4. **Worst-Case Pre-Dispatch Cost Formula:**  
   Computes conservative reservation worst case:
   `worst_case_usd = round((est_prompt / 1e6) * worst_input_rate + (effective_max_out / 1e6) * output_rate + 1e-6, 6)`
   where `worst_input_rate = cache_write_usd_per_m` (`$10.00/1M`) when `include_cache_write_worst_case=True` so cold prompt cache writes cannot exceed the pre-dispatch reservation.
5. **Global Sandbox Cap Reservation (`<= USD 50.00`):**  
   If `worst_case_usd <= max_request_cost_usd`, `SandboxGuardrailController.reserve_request(...)` atomically reserves `worst_case_usd` under `max_spend_usd <= 50.00`, `max_requests <= 100`, `max_prompts <= 50`.

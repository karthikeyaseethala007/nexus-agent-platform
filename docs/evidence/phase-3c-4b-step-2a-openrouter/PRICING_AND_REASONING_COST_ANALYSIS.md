# Pricing and Reasoning Cost Analysis: `openai/gpt-6.2-astra-pro`

**Date:** `2026-11-28`  
**Authoritative Source:** `https://openrouter.ai/openai/gpt-6.2-astra-pro/` (retrieved `2026-11-28`)

---

## 1. Verified Rate Schedule

| Token / Feature Category | Verified Unit Rate | Applicability Condition |
| :--- | :---: | :--- |
| Standard Input Tokens | **`$8.00 / 1M tokens`** | `prompt_tokens <= 272,000` |
| Output Tokens (incl. Reasoning Tokens) | **`$40.00 / 1M tokens`** | Pro reasoning billed at output rate |
| Cache Read Tokens | **`$0.40 / 1M tokens`** | Cache hit |
| Cache Write Tokens | **`$10.00 / 1M tokens`** | Prompt cache creation |
| Context `> 272,000` tokens / Regional EU | Higher tier (`$9.60/$48.00` EU noted) | Fails closed (`UNKNOWN_PROVIDER_PRICE`) in guardrails |

---

## 2. Section 4 Contract Audit Findings (`audit_openrouter_contract_for_model`)

1. **Does the output token limit include reasoning tokens?** Yes (`max_tokens` caps combined output + reasoning on OpenAI/OpenRouter). However, unmodified protected `ChatRequest` / `ModelMetadata` defaults allow up to `max_output_tokens=128,000` (`$5.12` output alone) and `context_window=1,050,000` (`> 272,000` unverified tier!). At `272,000` input + `128,000` output (`compute_gpt62_astra_pro_bounded_ceiling_usd`), a single uncapped turn reaches **`$7.296001`** (`7` turns exceed `$50.00` total sandbox budget).
2. **Can a separate reasoning-token limit be enforced in existing `OpenRouterAdapter`?** **No.** [model_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_adapters.py) sends only `{"effort": request.reasoning_effort}` (`ChatRequest` has no `reasoning.max_tokens` and does not clamp `prompt_tokens <= 272_000`). Pro mode forces `reasoning.mode = "pro"`.
3. **Does `OpenRouterAdapter` return usage fields sufficient for settlement?** **No.** Protected `OpenRouterAdapter.normalize_response` and `normalize_stream_chunk` discard `usage.completion_tokens_details.reasoning_tokens` (`TokenUsage` lacks `reasoning_tokens` and `cache_write_tokens`).
4. **Does `ModelManager.calculate_cost` account for all billable token categories?** **No.** It ignores standalone `reasoning_tokens` (if excluded from `completion_tokens`) and ignores `cache_write_usd_per_m`.

---

## 3. Fail-Closed Resolution Implemented in `qualification_guardrails.py`

Because protected Phase 3B files (`src/core/*`) must NOT be modified:
- Added `compute_openrouter_actual_cost_with_reasoning(...)` cleanly handling `reasoning_tokens` at `$40/1M`, `cache_write_tokens` at `$10/1M`, `total_tokens` disambiguation, and failing closed (`UNBOUNDED_REASONING_COST`) on zero/missing/ambiguous usage or `> 272,000` prompt tokens.
- Added `compute_gpt62_astra_pro_bounded_ceiling_usd(...)` cleanly computing bounded worst-case reservation (`$0.455681` at `16k in / 8,192 out`; `$7.296001` at `272k in / 128k out`).
- Kept unmodified runtime readiness & `build_verified_sandbox_pricing` **explicitly blocked (`UNBOUNDED_REASONING_COST` / `UNKNOWN_PROVIDER_PRICE`)** whenever using the unmodified protected Phase 3B `OpenRouterAdapter` without an explicit bounded wrapper.

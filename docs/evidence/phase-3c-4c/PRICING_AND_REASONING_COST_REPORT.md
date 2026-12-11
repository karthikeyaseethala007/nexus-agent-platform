# Phase 3C.4C: Pricing & Reasoning Cost Report

**Date:** `2026-11-28`

---

## 1. Authoritative Rate Table Used (`openai/gpt-6.2-astra-pro`, `<=272k` Tier)

Source in repo: [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L965-L1037) (`PricingCatalogue` record verified date `2026-11-28`):

| Token Dimension | Rate (USD / 1M tokens) | Runtime Handling in `reconcile_openrouter_cost` |
| :--- | :---: | :--- |
| Uncached Prompt Input (`<= 272,000`) | `$8.00` | `uncached_input = prompt_tokens - cached_tokens - cache_write_tokens` |
| Prompt Cache Read (`cached_tokens`) | `$0.40` | Extracted from `prompt_tokens_details.cached_tokens` / `cache_read_input_tokens` |
| Prompt Cache Write (`cache_write_tokens`) | `$10.00` | Extracted from `prompt_tokens_details.cache_write_tokens` / `cache_creation_input_tokens` / `cache_creation_tokens` |
| Output + Reasoning Tokens | `$40.00` | Billed via `billable_output_tokens` disambiguated cleanly using `total_tokens` |
| Prompt Input `> 272,000` | Unverified Tier | Rejected pre-dispatch **and** post-response (`UNKNOWN_PROVIDER_PRICE` / `UNKNOWN` retention) |

---

## 2. Reasoning Token Disambiguation Rule (`extract_openrouter_raw_usage`)

1. **`reasoning_tokens` ALREADY included in `completion_tokens`:**  
   When `total_tokens == prompt_tokens + completion_tokens` (and `reasoning_tokens <= completion_tokens`), `billable_output_tokens = completion_tokens` (`reasoning_included_in_completion = True`).  
   *Verified:* `10,000` input (`$0.08`) + `4,000` completion including `3,000` reasoning (`$0.16`) settles at **`$0.24`**, **never** `$0.36`.
2. **`reasoning_tokens` EXCLUDED from `completion_tokens`:**  
   When `reasoning_tokens > 0` and `total_tokens == prompt_tokens + completion_tokens + reasoning_tokens`, `billable_output_tokens = completion_tokens + reasoning_tokens` (`reasoning_included_in_completion = False`).  
   *Verified:* `10,000` input (`$0.08`) + `1,000` completion + `3,000` separated reasoning (`$0.16`) settles once at **`$0.24`**.
3. **Cache Read + Cache Write Reconciliation:**  
   *Verified:* `10,000` prompt (`4,000` cached @ `$0.40/1M` = `$0.0016`, `2,000` cache write @ `$10/1M` = `$0.02`, `4,000` uncached @ `$8/1M` = `$0.032`) + `1,000` output (`$0.04`) settles at **`$0.0936`**.
4. **Contradictory / Absent / Zero Usage:**  
   Never inferred, guessed, or settled as `$0.00` — flagged `is_valid=False` and recorded as `SettlementStatus.UNKNOWN`.

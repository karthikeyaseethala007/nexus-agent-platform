# Phase 3C.4D Step 2C: Model and Route Approval Scope

**Date:** `2026-11-28`  
**Policy Rule:** Repository catalogue presence, verified static prices, and synthetic offline runs NEVER confer live voice qualification or production approval.

---

## 1. Proposed Step 3 Model Scope

| Exact Model ID | Step 3 Role | Verified Pricing Scope (Step 2B Evidence) | Cache Write Behavior (Fail-Closed) | Live Voice Qualified? | Voice Certified? | Approval Rule for Step 3 |
| :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| **`openai/gpt-4o-mini`** | **Initial Live Candidate (Mandatory First)** | Input `$0.15/1M`, Output `$0.60/1M`, Cache Read `$0.075/1M` (`VERIFIED`, `128k` ctx, `16,384` max out) | Repo `cache_write_usd_per_m = None` (`NOT_PUBLISHED` separate fee). Step 2B guard forces **`UNKNOWN` settlement & retained reservation** if `cache_write_tokens > 0` ever arrives | **No** (`0` live calls) | **No** *(static flag in `model_manager.py:669` is NOT Step 3 qualification)* | Must be the **sole** initially authorized model for Step 3 single-session qualification |
| **`openai/gpt-4o`** | **Optional Higher-Cost Fallback (NOT Auto-Enabled)** | Input `$2.50/1M`, Output `$10.00/1M`, Cache Read `$1.25/1M` (`VERIFIED`, `128k` ctx, `16,384` max out) | Repo `cache_write_usd_per_m = None` (`NOT_PUBLISHED`). Same fail-closed **`UNKNOWN`** guard applies | **No** (`0` live calls) | **No** | **Do not enable automatically.** Permitted only via a separate explicit operator authorization if `gpt-4o-mini` fails quality/latency targets |
| **`qwen/qwen3-235b-a22b`** | **EXCLUDED** | **`AMBIGUOUS`** (repo `$0.20/$0.60/$0.05` diverges across multi-provider routes `~$0.09–$0.455` in / `~$0.55–$3.50` out); Cache Write `NOT_PUBLISHED` | Fail closed | **No** | **No** | Excluded until upstream OpenRouter provider route is pinned and verified in `PricingCatalogue` (`OF-2B-02`) |
| **`openai/gpt-6.2-astra-pro`** | **EXCLUDED** | `<=272k` verified (`$8/$40/$0.40/$10`), `>272k` blocked (`OF-3C4B-02`) | `VERIFIED` `<=272k` (`$10/1M`) via `GuardedOpenRouterRuntime` only | **No** | **`False`** (`BLOCKED_NON_VOICE_CERTIFIED`) | Preserved strictly as general-purpose Pro reasoning model; excluded from voice pipeline |

---

## 2. Routing Invariants Enforced

1. **OpenRouter Gateway Only:** `ModelManager` + `GuardedOpenRouterRuntime` + `validate_and_estimate_openrouter_request` enforce `ProviderType.OPENROUTER` with `allow_model_substitution=False` and `ExecutionMode.LIVE_ONLY` (no `MockProviderAdapter`, no silent fallback to another model or direct provider).
2. **Cache-Write Safety Invariant:** Because `openai/gpt-4o-mini` and `openai/gpt-4o` carry `cache_write_usd_per_m=None` in [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py#L343-L355), Step 2B's hardened `reconcile_openrouter_cost` ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L605-L617)) MUST remain untouched so any non-zero upstream `cache_write_tokens` settles as `SettlementStatus.UNKNOWN` and retains the pre-dispatch reservation.

# Phase 3C.4D Step 2B: OpenRouter Candidate Pricing Verification

**Date Checked:** `2026-11-28`  
**Verification Method:** Read-only public documentation inspection + repository `PricingCatalogue` ([pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py#L343-L366)) audit. Zero OpenRouter API calls executed. Missing cache-write pricing kept strictly uninvented (`None` / unknown in `PricingCatalogue`).

---

## 1. Pricing Verification Table

| Exact Model ID | Pricing Category | Repo Rate (`PricingCatalogue`) | Published OpenRouter Documentation | Unit | Conditions / Tiers | Verification Status | Source URL & Date Checked |
| :--- | :--- | :---: | :---: | :--- | :--- | :---: | :--- |
| `openai/gpt-4o-mini` | Input | `$0.15` | `$0.15` | USD / 1M tokens | Standard tier (`128k` context, `16,384` max out) | **`VERIFIED`** | `https://openrouter.ai/openai/gpt-4o-mini` (`2026-11-28`) |
| `openai/gpt-4o-mini` | Output | `$0.60` | `$0.60` | USD / 1M tokens | Standard tier | **`VERIFIED`** | `https://openrouter.ai/openai/gpt-4o-mini` (`2026-11-28`) |
| `openai/gpt-4o-mini` | Cache Read | `$0.075` | `$0.075` | USD / 1M tokens | Automatic OpenAI prompt caching (`0.5x`) for qualifying prefixes `> 1,024` tokens | **`VERIFIED`** | `https://openrouter.ai/openai/gpt-4o-mini`, `https://openrouter.ai/docs/features/prompt-caching` (`2026-11-28`) |
| `openai/gpt-4o-mini` | Cache Write | `None` *(kept unknown)* | No separate cache-write fee (`$0` extra surcharge on pre-GPT-5.6 OpenAI models per docs; no separate numeric field mapped in repo) | USD / 1M tokens | Pre-GPT-5.6 OpenAI caching rule | **`NOT_PUBLISHED`** *(separate fee not published; repo field kept `None`; fails closed if `cache_write_tokens > 0` reported)* | `https://openrouter.ai/docs/features/prompt-caching` (`2026-11-28`) |
| `openai/gpt-4o` | Input | `$2.50` | `$2.50` | USD / 1M tokens | Standard tier (`128k` context, `16,384` max out) | **`VERIFIED`** | `https://openrouter.ai/openai/gpt-4o` (`2026-11-28`) |
| `openai/gpt-4o` | Output | `$10.00` | `$10.00` | USD / 1M tokens | Standard tier | **`VERIFIED`** | `https://openrouter.ai/openai/gpt-4o` (`2026-11-28`) |
| `openai/gpt-4o` | Cache Read | `$1.25` | `$1.25` | USD / 1M tokens | Automatic OpenAI prompt caching (`0.5x`) for qualifying prefixes `> 1,024` tokens | **`VERIFIED`** | `https://openrouter.ai/openai/gpt-4o`, `https://openrouter.ai/docs/features/prompt-caching` (`2026-11-28`) |
| `openai/gpt-4o` | Cache Write | `None` *(kept unknown)* | No separate cache-write fee (`$0` extra surcharge on pre-GPT-5.6 OpenAI models per docs; no separate numeric field mapped in repo) | USD / 1M tokens | Pre-GPT-5.6 OpenAI caching rule | **`NOT_PUBLISHED`** *(repo field kept `None`; fails closed if `cache_write_tokens > 0` reported)* | `https://openrouter.ai/docs/features/prompt-caching` (`2026-11-28`) |
| `qwen/qwen3-235b-a22b` | Input | `$0.20` | Variable by backing provider & model variant (`~$0.09–$0.455`, e.g. `-2507` Instruct / Thinking routes) | USD / 1M tokens | Multi-provider OpenRouter routing (`Nitro` / `Floor` / `Balanced`), `131,072` context (`262k` on some hosts), `16,384` max out in repo | **`AMBIGUOUS`** | `https://openrouter.ai/qwen/qwen3-235b-a22b` (`2026-11-28`) |
| `qwen/qwen3-235b-a22b` | Output | `$0.60` | Variable by backing provider & variant (`~$0.55–$1.82` Instruct; `~$3.50` Thinking-2507) | USD / 1M tokens | Multi-provider aggregator variance | **`AMBIGUOUS`** | `https://openrouter.ai/qwen/qwen3-235b-a22b` (`2026-11-28`) |
| `qwen/qwen3-235b-a22b` | Cache Read | `$0.05` | Backing-provider dependent (varies by upstream endpoint / sticky routing) | USD / 1M tokens | Endpoint-dependent | **`AMBIGUOUS`** | `https://openrouter.ai/qwen/qwen3-235b-a22b` (`2026-11-28`) |
| `qwen/qwen3-235b-a22b` | Cache Write | `None` *(kept unknown)* | Not published uniformly across OpenRouter multi-provider hosts | USD / 1M tokens | Backing-provider dependent | **`NOT_PUBLISHED`** | `https://openrouter.ai/qwen/qwen3-235b-a22b` (`2026-11-28`) |

---

## 2. Unresolved Ambiguities

1. **`qwen/qwen3-235b-a22b` Route Price Drift:** Repository `PricingCatalogue` carries static `$0.20/$0.60/$0.05`, whereas OpenRouter public aggregator routes vary significantly depending on active provider (`Floor` vs `Nitro` vs `-2507` variant). **Must pin exact OpenRouter upstream provider / inspect `/api/v1/models` rate only when live sandbox qualification is explicitly authorized.**
2. **Cache Write Policy:** Repo `PricingCatalogue.cache_write_usd_per_m` remains strictly `None` (`UNKNOWN`) for all three models. In [openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L605-L618), any upstream response reporting `cache_write_tokens > 0` on a model where `cache_write_usd_per_m is None` now raises `UNKNOWN_PROVIDER_PRICE` and settles as `SettlementStatus.UNKNOWN` retaining the reservation.

# Phase 3C.4C: OpenRouter Usage Field Trace

**Date:** `2026-11-28`

---

## 1. End-to-End Field Loss Analysis vs Phase 3C.4C Raw Interception

| Raw Provider JSON / SSE Field | Protected Phase 3B Behavior (`OpenRouterAdapter` / `TokenUsage`) | Phase 3C.4C Guarded Runtime Capture ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py)) |
| :--- | :--- | :--- |
| `id` / `request_id` | Captured on response metadata when present | Captured on both raw JSON response & SSE frames (`OpenRouterRawUsage.request_id`) and used with `tenant_id` as idempotency key. |
| `usage.prompt_tokens` / `input_tokens` | Cast via `int(raw.get(...) or 0)` (conflates absent with `0`) | Strictly parsed (`None` if absent vs `0` if explicit `0`); missing or negative/bool rejected (`UNKNOWN`). |
| `usage.completion_tokens` / `output_tokens` | Cast via `int(raw.get(...) or 0)` (conflates absent with `0`) | Strictly parsed (`None` if absent vs `0` if explicit `0`); missing or negative/bool rejected (`UNKNOWN`). |
| `usage.completion_tokens_details.reasoning_tokens` | **Dropped** in `normalize_response` and `normalize_stream_chunk` | Extracted prior to normalization via `_InterceptingAsyncTransport`; reconciled against `total_tokens` (`included` vs `excluded`) without double-counting. |
| `usage.prompt_tokens_details.cached_tokens` / `cache_read_input_tokens` | Captured when inside `prompt_tokens_details.cached_tokens`; coerced to `0` if absent | Extracted preserving `None` vs `0`; validated against `cached + cache_write <= prompt_tokens`; priced at `$0.40/1M` for Astra Pro. |
| `usage.prompt_tokens_details.cache_write_tokens` / `cache_creation_input_tokens` | **Dropped** in `normalize_response`, `normalize_stream_chunk`, `TokenUsage`, `ModelManager.calculate_cost`, and `model_usage_ledger` | Extracted prior to normalization preserving `None` vs `0`; validated against `prompt_tokens`; priced at `$10.00/1M` (`PricingCatalogue.cache_write_usd_per_m`). |
| `usage.total_tokens` | Copied as int (`0` if absent) | Used to disambiguate whether `reasoning_tokens` is included inside `completion_tokens` (`p + c == total`) or separate (`p + c + r == total`), rejecting arithmetically contradictory payloads (`UNKNOWN`). |
| Absent / empty `usage={}` / missing SSE final usage | Treated silently as `$0.00` cost in `ModelManager.execute_chat_with_fallback`; ignored in `ModelManager.execute_stream` | Fails validation (`is_valid=False`), transitions settlement to `SettlementStatus.UNKNOWN`, and retains pre-dispatch estimated cost in `SandboxGuardrailController._retained_ambiguous_usd` (never `$0.00`). |
| `choices[0].message.reasoning_details` / deltas | Preserved by `OpenRouterAdapter` | Still preserved opaquely end-to-end; never written to logs (`to_safe_audit_dict()` logs count only). |
| `tool_calls` (`id`, `function.name`, `function.arguments`) | Preserved by `OpenRouterAdapter` | Still preserved end-to-end across non-stream and SSE streams; IDs recorded in `preserved_tool_call_ids`. |

---

## 2. Capture Point Confirmation

Usage in Phase 3C.4C is **captured from raw provider JSON and raw SSE byte streams** inside `_InterceptingAsyncTransport` (`GuardedOpenRouterAdapter` wrapping injected `httpx.AsyncBaseTransport` / `httpx.AsyncClient._transport`), strictly **before** protected `OpenRouterAdapter.normalize_response` or `normalize_stream_chunk` discards fields. It does **not** rely on reading back the already-lossy 4-field `TokenUsage` output.

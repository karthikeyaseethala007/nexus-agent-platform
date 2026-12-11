# Phase 3C.4C: Streaming SSE Usage Accounting Report

**Date:** `2026-11-28`

---

## 1. Raw SSE Stream Interception Architecture

- Protected `ModelManager.execute_stream` performs no token billing, and protected `OpenRouterAdapter.normalize_stream_chunk` drops `completion_tokens_details.reasoning_tokens` and `cache_write_tokens`.
- `GuardedOpenRouterAdapter` installs `_RawInterceptingByteStream` on `text/event-stream` HTTP responses so every SSE byte chunk is fed verbatim to `OpenRouterSSEUsageAccumulator` **simultaneously** as `OpenRouterAdapter.execute_stream` iterates lines.

## 2. SSE Edge Cases Handled & Verified

| SSE Scenario | Behavior in `OpenRouterSSEUsageAccumulator` | Verified Test |
| :--- | :--- | :--- |
| Short text delta (`"Hi"`) + large hidden reasoning (`4,000` tokens) in usage-only terminal chunk (`choices: []`, `usage: {...}`) + `[DONE]` | Ignores emitted text length; extracts `reasoning_tokens=4000`, `cached_tokens=1000`, `cache_write_tokens=1000`, settles `$0.1948`. | `test_04` |
| Odd-byte split JSON lines + `: keepalive` comments + duplicate identical terminal usage chunk | Reassembles buffered UTF-8 lines across arbitrary read splits; treats identical duplicate terminal usage idempotently. | `test_05` |
| Stream terminates cleanly with `finish_reason="stop"` and `[DONE]`, omitting `usage` | Rejects zero-cost fallback; marks `SettlementStatus.UNKNOWN`, sets `confirmed_cost_usd=None`, retains reservation in `retained_ambiguous_usd`. | `test_06` |
| Upstream `httpx.ReadError` aborts mid-stream (wrapped as `ProviderResponseError` by `OpenRouterAdapter`) | `mark_stream_aborted` forces `UNKNOWN`, retains reservation atomically, re-raises transport error cleanly. | `test_07` |
| Malformed JSON in SSE `data:` line or conflicting duplicate terminal usage payloads (`total=1500` vs `total=1100`) | Fails closed with `UNKNOWN` and retains estimated reservation (`never $0.00`). | `test_08` |
| Multi-chunk `reasoning_details` & `tool_calls` deltas | Preserves opaque `reasoning_details` count and assembled `tool_calls` IDs/names/arguments on settlement metadata without logging reasoning text. | `test_04`, `test_18` |

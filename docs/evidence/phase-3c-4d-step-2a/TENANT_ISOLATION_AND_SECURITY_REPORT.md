# Phase 3C.4D Step 2A: Tenant Isolation & Security Report

**Date:** `2026-11-28`

---

## 1. Verified Security, Privacy, & Governance Controls

- **Exclusive Guarded Route:** Setting `enable_streaming_llm=True` without `GuardedOpenRouterRuntime` raises `SpeechUnauthorizedError` immediately (`test_streaming_worker_missing_usage_retains_unknown_and_requires_guarded_runtime`). Legacy `ModelManager.execute_stream` and `execute_chat_with_fallback` cannot be used on the streaming voice path.
- **`LIVE_ONLY` & No Mock Fallback:** Registering `MockProviderAdapter` under `ExecutionMode.LIVE_ONLY` raises `ProviderNotConfiguredError`.
- **Reasoning & Tool Isolation:** `SECRET_REASONING_NEVER_SPEAK`, `call_hid_1`, `hidden_fn`, and JSON tool arguments were verified completely absent from all `ClauseChunk`s (`emitted_clauses`) and TTS payloads; tool IDs stay isolated on `requested_tool_call_ids`.
- **Prometheus Cardinality Hygiene:** All `SpeechUsageMetrics` and error exports preserve Phase 3C.2 bounded labels (`provider`, `operation`, `result`) — zero `tenant_id`, transcript text, reasoning text, or credentials added to metric labels.
- **Tenant Isolation:** Settlement records (`tenant-2a` vs `tenant-2b`), `VoiceSessionContext`, and WebRTC room streams remain strictly tenant-scoped across both offline unit runs and loopback SFU tests.
- **Live Flags & Spend:** `REAL_PROVIDER_BENCHMARKS_ENABLED` unset, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` unset, `allow_live_execution=False`, `$0.00` spend, `0` external calls.

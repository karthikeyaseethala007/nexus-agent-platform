# Phase 3C.4D Step 1: Security & Tenant Isolation Report

**Date:** `2026-11-28`

---

## 1. Security Invariants Enforced & Verified

- **Governance & Credential Preservation:** `VoiceStreamingTurnAdapter` delegates every request to `GuardedOpenRouterRuntime.execute_stream`, invoking `ModelManager.validate_request_governance` and `ModelManager.resolve_credential_with_mode` without bypass.
- **`LIVE_ONLY` & Mock Prohibition:** `ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)` blocks `MockProviderAdapter` registration (`ProviderNotConfiguredError`) and prohibits silent fallback (`test_05`).
- **Explicit Per-Request Cost Ceiling & Global USD 50 Cap:** Benchmark turns lacking an explicit `max_request_cost_usd` fail closed pre-dispatch (`0` HTTP sends); incomplete/cancelled streams settle as `SettlementStatus.UNKNOWN` retaining budget in `_retained_ambiguous_usd` (`test_04`, `test_05`).
- **Tenant Isolation:** `OpenRouterSettlementLedger` isolates settlement records by `(tenant_id, request_id)` (`tenant-voice-a` vs `tenant-voice-b`, `test_05`).
- **Reasoning & Tool JSON Isolation from Spoken Audio:** `VoiceStreamingTurnAdapter` forwards only assistant `delta_text` toward spoken output; injected `reasoning_details` (`INTERNAL_CHAIN_OF_THOUGHT_DO_NOT_SPEAK`) and `tool_calls` JSON/IDs (`call_order_99`, `get_order`) were verified excluded (`reasoning_leaked_to_tts=False`, `tool_json_leaked_to_tts=False`, `test_03`).
- **Live Locks Untouched:** `REAL_PROVIDER_BENCHMARKS_ENABLED` unset, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` unset, `SandboxGuardrailConfig.allow_live_execution=False`; attempting `TransportMode.LIVE` fails closed with `LIVE_EXECUTION_DISABLED` (`test_05`).

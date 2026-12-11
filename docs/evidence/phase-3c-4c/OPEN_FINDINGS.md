# Phase 3C.4C: Open Findings Register

**Date:** `2026-11-28`

---

## Remaining Findings & Non-3C.4C Readiness Blockers

| Finding ID | Severity | Area | Status | Details |
| :--- | :---: | :--- | :--- | :--- |
| `OF-OR-01` (Guarded Runtime) | Resolved for Guarded Path | Runtime OpenRouter Reasoning Cost Accounting | **Resolved (`GuardedOpenRouterRuntime`)** | `UNBOUNDED_REASONING_COST` is resolved when routing through `GuardedOpenRouterRuntime` + `GuardedOpenRouterAdapter` + `OpenRouterSettlementLedger` with an explicit `max_request_cost_usd` ceiling configured. |
| `OF-3C4C-01` | Architectural Boundary (By Design) | Protected Phase 3B Core Direct Callers | **Open (Requires Core Authorization if Direct Calls Bypass Wrapper)** | Direct unguarded callers of `ModelManager.execute_chat_with_fallback` or `ModelManager.execute_stream` still hit protected 4-field `TokenUsage` and `model_usage_ledger` (`ON CONFLICT DO NOTHING`, omits `cache_write_tokens`, treats empty usage as `$0.00`) because protected Phase 3B files are unmodified. |
| `OF-3C4C-02` | Configuration Requirement | Explicit Per-Request Ceiling | **Fail-Closed Until Configured** | `SandboxGuardrailConfig.max_request_cost_usd` defaults intentionally to `None` (no default invented); deployments must configure an explicit positive USD ceiling before dispatch. |
| `OF-3C4B-02` | Blocker for Voice Routing | Model Voice Certification | **Still `is_voice_certified=False`** | `openai/gpt-6.2-astra-pro` remains blocked for real-time voice pipeline execution (`require_voice_certified=True`). |
| `OF-3C4B-03` | Live Readiness Blocker | CENTRAL Credentials & Live Triple Locks | **Unprovisioned / Disabled** | OpenRouter `CENTRAL` sandbox key remains unprovisioned (`CREDENTIAL_SOURCE_UNCONFIGURED`) and live execution locks remain disabled outside Phase 3C.4C scope. |

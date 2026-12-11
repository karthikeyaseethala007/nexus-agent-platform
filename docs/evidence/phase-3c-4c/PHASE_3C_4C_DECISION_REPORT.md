# Phase 3C.4C Decision Report: Runtime OpenRouter Reasoning Cost Accounting Remediation

**Project:** Nexus Agent Platform  
**Phase:** `3C.4C` — Runtime OpenRouter Reasoning Cost Accounting Remediation  
**Date:** `2026-11-28`

---

## 1. Decision

**DECISION: PASS** *(for the Phase 3C.4C guarded OpenRouter runtime path)*

All Phase 3C.4C §9 acceptance criteria are met via an additive guarded implementation in [openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py) with **zero modification** to protected Phase 3B files:

1. **Raw Usage Capture Prior to Field Loss:** `GuardedOpenRouterAdapter` intercepts raw provider JSON and raw SSE byte streams before `OpenRouterAdapter` drops `completion_tokens_details.reasoning_tokens` and `cache_write_tokens` (`prompt_tokens_details.cache_write_tokens` / `cache_creation_input_tokens`), distinguishing missing (`None`) vs explicit zero (`0`).
2. **Exact Reasoning & Cache-Write Billing Without Double Counting:** Uses `total_tokens` to disambiguate `reasoning_tokens` included in vs excluded from `completion_tokens`, applies `$8.00/1M` input (`<=272k`), `$0.40/1M` cache read, `$10.00/1M` cache write, and `$40.00/1M` output/reasoning rates, and rejects contradictory/missing/zero usage (`SettlementStatus.UNKNOWN`, retaining budget reservation conservatively).
3. **Pre-Dispatch Context, Output, & Cost Bounds:** Enforces `<= 272,000` input tokens, explicit `max_tokens` (and optional `reasoning_max_tokens`), explicit non-invented `max_request_cost_usd` ceiling (failing closed when unset), atomic USD 50 `SandboxGuardrailController` reservations, `ModelManager` `LIVE_ONLY` + credential resolution, and no silent model/provider substitution.
4. **Idempotent Settlement & Multi-Turn Continuity:** Settles idempotently keyed by `(tenant_id, request_id)`, preserves `reasoning_details` opaquely and `tool_calls` IDs/names/arguments, and excludes secrets and raw reasoning text from logs.
5. **Verification & Integrity:** **`53/53`** offline tests passed (`0.36s`), external network calls = **`0`**, spend = **`USD 0.00`**, and all protected Phase 3B SHA-256 hashes remain **100% unchanged**.

---

## 2. Explicit Scope Boundaries & Stop Notice

- **Direct Unguarded Core Calls:** Any caller bypassing `GuardedOpenRouterRuntime` and invoking protected `ModelManager.execute_chat_with_fallback` directly still encounters unmodified Phase 3B `TokenUsage` / `model_usage_ledger` limits (smallest proposed protected diff documented in [WRAPPER_FEASIBILITY_REPORT.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4c/WRAPPER_FEASIBILITY_REPORT.md)).
- **Non-Accounting Sandbox Readiness Blockers Remain Active:** `openai/gpt-6.2-astra-pro` (`is_voice_certified=False`), missing `CENTRAL` credentials (`CREDENTIAL_SOURCE_UNCONFIGURED`), unset explicit runtime `max_request_cost_usd` default, and disabled live execution locks remain intact.
- **Stopped after Phase 3C.4C:** No sandbox credential provisioning, live provider calls, Phase 3C.4D work, or Git operations were performed.

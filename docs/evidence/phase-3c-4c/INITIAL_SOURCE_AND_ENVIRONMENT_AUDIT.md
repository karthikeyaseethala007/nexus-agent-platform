# Phase 3C.4C: Initial Source & Environment Audit

**Date:** `2026-11-28`  
**Authorization Scope:** Phase 3C.4C only (offline runtime OpenRouter reasoning & cache-write cost accounting remediation; zero external provider calls, zero spend, live flags disabled).

---

## 1. Audited Core & Guardrail Components

| Component | Path | Key Observations |
| :--- | :--- | :--- |
| Protected OpenRouter Adapter | [model_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_adapters.py) | `OpenRouterAdapter` supports injected `http_transport` / `http_client` and preserves `reasoning_details` + `tool_calls`, but `normalize_response` and `normalize_stream_chunk` extract only 4 fields (`prompt_tokens`, `cached_tokens`, `completion_tokens`, `total_tokens`), dropping `completion_tokens_details.reasoning_tokens` and `cache_write_tokens`. |
| Protected Model Manager | [model_manager.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py) | `TokenUsage` has 4 fields (no `reasoning_tokens` or `cache_write_tokens`). `execute_chat_with_fallback` writes `calculate_cost()` to `model_usage_ledger` before returning `ChatResponse`; `execute_stream` performs no cost settlement. |
| Protected Pricing Catalogue | [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) | `VersionedPricingRecord` already includes `cache_write_usd_per_m` and `context_length_tier`, and `calculate_call_cost` supports `cache_write_tokens`. |
| Protected Persistence & Schema | [model_persistence.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_persistence.py) & [schema_migrations.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/schema_migrations.py) | `model_usage_ledger` stores `prompt_tokens`, `cached_tokens`, `completion_tokens`, `total_tokens`, `cost_usd` with `ON CONFLICT (tenant_id, request_id) DO NOTHING`; lacks `reasoning_tokens`, `cache_write_tokens`, or `settlement_status`. |
| Runtime & Agent Schemas | [config_schema.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/config_schema.py) & [agent_config.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/agent_config.py) | No pre-existing per-request USD cost ceiling field exists in `CanonicalRuntimeConfig` or agent config. |
| Qualification Guardrails | [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py) | Contains `GPT62_ASTRA_PRO_*` constants, `SandboxGuardrailConfig` (`max_spend_usd=50.0`), atomic `SandboxGuardrailController`, and `compute_openrouter_actual_cost_with_reasoning`. Previously blocked runtime OpenRouter Pro execution with `UNBOUNDED_REASONING_COST`. |

---

## 2. Environment Baseline Confirmation

- `REAL_PROVIDER_BENCHMARKS_ENABLED`: unset
- `NEXUS_PHASE3C4B_LIVE_AUTHORIZED`: unset
- `SandboxGuardrailConfig.allow_live_execution`: `False` (default)
- Outbound network / external DNS / real provider requests: `0`
- Confirmed external spend: `USD 0.00`

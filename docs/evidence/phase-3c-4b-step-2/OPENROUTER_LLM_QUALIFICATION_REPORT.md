# Phase 3C.4B Step 2: OpenRouter LLM Qualification Report

**Date:** `2026-11-27`  
**Decision:** **NO-GO** (Blocked at Preflight — Not Executed Live)  
**Adapter Inspected:** Canonical `OpenRouterAdapter` in [model_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_adapters.py)

---

## 1. Execution Status

Live sandbox qualification through `ModelManager` / `OpenRouterAdapter` was **NOT EXECUTED** due to mandatory §4 / §9 preflight stop conditions:
1. Missing CENTRAL non-production OpenRouter credential (`OPENROUTER_API_KEY` / `NEXUS_SANDBOX_OPENROUTER_API_KEY` absent; `model_tenant_credentials` has **0** `__nexus_central__` rows -> `CREDENTIAL_SOURCE_UNCONFIGURED`).
2. Explicitly configured approved sandbox model unavailable (`OPENROUTER_MODEL` and `OPENROUTER_DEFAULT_MODEL` unset; `control_model_configs` has `0` rows).
3. Although [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) defines token rates for 6 OpenRouter gateway models (`openai/gpt-4o`, `openai/gpt-4o-mini`, `anthropic/claude-opus-4.5`, `anthropic/claude-sonnet-4.5`, `moonshotai/kimi-k2`, `qwen/qwen3-235b-a22b`), no bounded `pricing_usd_per_request` cap was provisioned for `SandboxGuardrailController` (`UNKNOWN_PROVIDER_PRICE`).
4. Live triple-lock closed (`LIVE_EXECUTION_DISABLED`).

---

## 2. Measurements

| Metric | Live Sandbox Result |
| :--- | :--- |
| Canonical OpenRouter streaming (`SSE`) verification | **UNAVAILABLE — NOT EXECUTED** (`0` live requests) |
| LLM time to first token (TTFT, ms) & completion latency | **UNAVAILABLE — NOT EXECUTED** |
| Usage accounting & normalized errors | **UNAVAILABLE — NOT EXECUTED** |
| `reasoning_details` & tool-call ID preservation | **UNAVAILABLE — NOT EXECUTED** (verified offline in Step 1/prior suites only) |

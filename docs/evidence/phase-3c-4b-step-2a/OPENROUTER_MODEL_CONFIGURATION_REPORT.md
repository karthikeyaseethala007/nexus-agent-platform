# Phase 3C.4B Step 2A: OpenRouter Model Configuration Report

**Date:** `2026-11-28`  
**Status:** Control-plane validation **IMPLEMENTED & TESTED OFFLINE**; Active runtime model selection **INTENTIONALLY UNSET / BLOCKED (`MISSING_MODEL_CONFIG`)** pending operator choice.

---

## 1. Adapter & Catalogue Findings

1. **Registered OpenRouter Models in [model_manager.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py) & [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py):**
   - **Voice-Certified (`is_voice_certified=True`, `supports_reasoning_effort=False`):** `openai/gpt-4o-mini` (`ModelTier.FAST_ECONOMICAL`, `$0.15/1M in`, `$0.60/1M out`), `openai/gpt-4o` (`ModelTier.MAIN_AGENT`, `$2.50/1M in`, `$10.00/1M out`), `qwen/qwen3-235b-a22b` (`ModelTier.ALT_ECONOMICAL`).
   - **Reasoning-Capable (`supports_reasoning_effort=True`, `is_voice_certified=False`):** `anthropic/claude-opus-4.5`, `anthropic/claude-sonnet-4.5`, `moonshotai/kimi-k2`.
2. **Mismatch Identified in `.env.example`:**
   - [`.env.example`](file:///Users/karthikeya.s/Documents/agent/.env.example) lists `OPENROUTER_DEFAULT_MODEL=meta-llama/llama-3.3-70b-instruct`, which is **absent** from both `ModelManager.catalog` and `PricingCatalogue`. Under strict fail-closed Step 2A rules (*"Do not silently choose a replacement model. Do not invent a model ID or pricing."*), Step 2A refuses to substitute another model silently.
3. **PostgreSQL Control Plane (`nexus_telephony`):**
   - `control_model_configs` rows: `0`; `control_agents` rows: `0`; `OPENROUTER_MODEL` / `OPENROUTER_DEFAULT_MODEL`: unset.

---

## 2. Reasoning & Tool-Call Preservation Verification (`OpenRouterAdapter`)

Verified directly in [model_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_adapters.py) and tested offline in `test_step2a_openrouter_adapter_preserves_reasoning_details_and_tool_call_ids`:
- `normalize_request` passes `reasoning: {"effort": ...}` when `supports_reasoning_effort=True`, forwards `assistant.reasoning_details` verbatim across turns, and preserves `tool_calls` and `tool_call_id`.
- `normalize_response` and `normalize_stream_chunk` extract `reasoning_details` opaquely onto `ChatResponse.reasoning_details` / `StreamChunk.reasoning_details` without concatenating reasoning traces into visible `content`, and preserve `ToolCall(id=..., name=..., arguments=...)`.

---

## 3. Fail-Closed Control-Plane Rules Implemented

Implemented `validate_openrouter_model_config(...)` in [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py):
- Rejects missing/blank `model_id` (`MISSING_MODEL_CONFIG`).
- Rejects models absent from `ModelManager.catalog` (`MISSING_MODEL_CONFIG`) or `PricingCatalogue` (`UNKNOWN_PROVIDER_PRICE`).
- Rejects missing/disabled `control_model_configs` rows or mismatched `credential_mode`.
- Enforces `ExecutionMode.LIVE_ONLY` and blocks `MockProviderAdapter` (`MOCK_FALLBACK_PROHIBITED`).

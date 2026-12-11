# Phase 3C.4D Step 1: Initial Source & Architecture Audit

**Date:** `2026-11-28`  
**Authorization Scope:** Phase 3C.4D Step 1 only (offline candidate assessment, streaming gap analysis, deterministic benchmark harness; zero external calls, zero spend, live flags disabled).

---

## 1. Inspected Components & Exact Call Trace

1. **Phase 3C.3 Voice Worker ([livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py#L495-L648)):**
   - `_invoke_llm` constructs `ChatRequest(..., is_voice=True)` and calls **`await self.model_manager.execute_chat_with_fallback(req)`** (`line 515`).
   - `_execute_voice_turn` awaits full completion of `_invoke_llm` (`line 559`) before constructing a single-shot `SpeechGenerationRequest(text=reply_text, ...)` (`lines 565-580`) and iterating `self.tts.synthesize_stream(...)` (`line 587`).
   - `StageTimingBreakdown.llm_ttft_ms` (`line 645`) currently records **full non-streaming LLM completion duration**, not first incremental token latency.
2. **Phase 3B Voice Worker ([livekit_agent.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/livekit_agent.py#L78-L94) & [session.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/session.py#L245-L253)):**
   - Also awaits **`await self.model_manager.execute_chat_with_fallback(req)`** (`session.py:252`), receiving a complete `ChatResponse` rather than token deltas.
3. **Model Manager (`ModelManager` in [model_manager.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py#L983-L1134)):**
   - Exposes `execute_chat_with_fallback` (returns `ChatResponse`; settles legacy 4-field `TokenUsage` to `model_usage_ledger`) **and** `execute_stream(request)` (`lines 1118-1133`), which yields `StreamChunk` directly from `OpenRouterAdapter.execute_stream`.
   - `ModelManager.execute_stream` performs **zero** cost estimation, reservation, reasoning/cache-write settlement, `CancellationContext` teardown, or reasoning/tool filtering.
4. **OpenRouter Adapter ([model_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_adapters.py#L758-L895)):**
   - `OpenRouterAdapter.execute_stream` supports SSE streaming (`stream_options: {"include_usage": True}`), emitting `StreamChunk(delta_text, tool_calls, finish_reason, usage, reasoning_details)`, while protected `normalize_stream_chunk` drops `reasoning_tokens` and `cache_write_tokens`.
5. **Guarded OpenRouter Accounting ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L1462-L1551)):**
   - `GuardedOpenRouterRuntime.execute_stream` preserves `ModelManager` governance & credentials, intercepts raw SSE lines, bounds `<=272k` input / `max_tokens` / explicit `max_request_cost_usd`, and settles idempotently keyed by `(tenant_id, request_id)` without mutating protected files.
6. **Repository Model Catalogue ([model_manager.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py#L459-L743), [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py#L121-L381), [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L977-L1037)):**
   - Contains 16 default `ModelMetadata` entries plus `openai/gpt-6.2-astra-pro` (`register_gpt62_astra_pro_model`, `is_voice_certified=False`).

---

## 2. Environment Baseline Confirmation

- `REAL_PROVIDER_BENCHMARKS_ENABLED`: unset
- `NEXUS_PHASE3C4B_LIVE_AUTHORIZED`: unset
- `SandboxGuardrailConfig.allow_live_execution`: `False`
- External API calls: `0` | Spend: `USD 0.00`

# Phase 3C.4D Step 1: Model Manager Streaming Gap Report

**Date:** `2026-11-28`

---

## 1. Exact End-to-End Call Path & Blocking Interface

```
STT final transcript
  -> LiveKitVoiceEngineWorkerSession._execute_voice_turn()   [livekit_worker_integration.py:559]
  -> _invoke_llm(user_text, turn_cancel)                     [livekit_worker_integration.py:515]
     CALLS: await model_manager.execute_chat_with_fallback(req)  <-- BLOCKS UNTIL FULL ChatResponse
  -> SpeechGenerationRequest(text=reply_text)                [livekit_worker_integration.py:571]
  -> self.tts.synthesize_stream(tts_req, ...)                [livekit_worker_integration.py:587]
```

*(Legacy Phase 3B `VoiceSession._run_turn` in [session.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/session.py#L252) likewise awaits `model_manager.execute_chat_with_fallback(req)` before calling TTS.)*

### Exact Gaps Preventing Incremental Voice Token Streaming Today
1. **Worker LLM Invocation Gap (`livekit_worker_integration.py:515` & `session.py:252`):** Both workers call `execute_chat_with_fallback` instead of an incremental streaming contract, buffering 100% of the LLM answer before TTS starts. As a result, `StageTimingBreakdown.llm_ttft_ms` measures full LLM generation latency rather than true TTFT.
2. **TTS Input Chunking Contract (`contracts.py` & `livekit_worker_integration.py:571`):** Both `CartesiaStreamingTTS` and `ElevenLabsStreamingTTS` accept a complete `SpeechGenerationRequest.text: str` rather than a continuous text-delta iterator; sentence/clause buffering is required so spoken clauses stream incrementally without spawning per-token WebSocket requests.
3. **Unaccounted Protected `ModelManager.execute_stream` (`model_manager.py:1118-1133`):** `ModelManager.execute_stream` already yields `StreamChunk` deltas from `OpenRouterAdapter.execute_stream`, **but**:
   - Performs zero usage accounting, zero `SandboxGuardrailController` reservation/cap checks, zero `reasoning_tokens` / `cache_write_tokens` capture, and zero terminal SSE usage validation (`UNKNOWN` retention).
   - Lacks explicit `CancellationContext` race/close wiring and lacks separation between spoken `delta_text` vs opaque `reasoning_details` and `tool_calls`.

---

## 2. Additive Streaming Bridge Proposal (`VoiceStreamingTurnAdapter`)

Implemented without modifying any protected Phase 3B file or Phase 3C.4E worker file in [voice_model_qualification.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voice_model_qualification.py):
- Consumes `GuardedOpenRouterRuntime.execute_stream(...)` (preserving `ModelManager` `LIVE_ONLY`, governance, credentials, `<=272k` / `max_tokens` / explicit `max_request_cost_usd` ceilings, USD 50 reservation, and idempotent `(tenant_id, request_id)` settlement).
- Emits incremental `VoiceSpokenDelta` events **strictly from assistant `delta_text`**, never passing `reasoning_details` or partial `tool_calls` JSON to TTS.
- Propagates `CancellationContext` via `asyncio.wait(..., FIRST_COMPLETED)` + `stream_gen.aclose()`, settling partial/aborted streams as `SettlementStatus.UNKNOWN` (retaining reservation).
- **Future Step Required for Live End-to-End Voice Streaming:** Wire `VoiceStreamingTurnAdapter` (plus a clause/sentence chunker into `CartesiaStreamingTTS` / `ElevenLabsStreamingTTS`) inside an authorized future update to `livekit_worker_integration.py` (untouched in Phase 3C.4D Step 1).

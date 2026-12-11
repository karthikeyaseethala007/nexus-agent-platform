# Phase 3C.4D Step 2A: Guarded Streaming Worker Integration Report

**Date:** `2026-11-28`

---

## 1. Integrated Call Path (`LiveKitVoiceEngineWorkerSession._execute_streaming_voice_turn`)

When `WorkerSessionSpec.enable_streaming_llm=True`:
1. `__init__` enforces fail-closed presence of `GuardedOpenRouterRuntime` (`SpeechUnauthorizedError` if omitted — unguarded `ModelManager.execute_stream` and `execute_chat_with_fallback` are never invoked).
2. `VoiceStreamingTurnAdapter(self.guarded_runtime).stream_turn(...)` dispatches `ChatRequest(..., is_voice=True)` through `GuardedOpenRouterRuntime.execute_stream`:
   - Preserves `ModelManager.validate_request_governance`, `ExecutionMode.LIVE_ONLY`, `resolve_credential_with_mode`, no mock fallback, no silent substitution, `<=272k` input check, `max_tokens` bound, explicit `max_request_cost_usd` ceiling, and USD 50 atomic controller reservation.
3. Incremental assistant `delta_text` feeds `ClauseSpeechChunker`; completed `ClauseChunk`s flow into bounded `clause_queue` (`maxsize=spec.max_clause_queue_size`), applying real async backpressure back onto the LLM delta callback if full.
4. `tts_consumer` opens **one** `IncrementalTTSSession` upon Clause #0 (`open_incremental_session`), pushes subsequent clauses incrementally while streaming 20ms PCM16 frames concurrently to `AudioStreamingPipeline` -> `LiveKitVoiceEngineBridge` (`MediaEgressGate`), **before the full LLM stream completes**.
5. Early stream exit / cancellation / missing terminal SSE usage finalizes inside `GuardedOpenRouterRuntime.execute_stream`'s `finally:` block, moving reservations to `SettlementStatus.UNKNOWN` (`_retained_ambiguous_usd`, never `$0.00`).
6. Legacy non-streaming callers (`enable_streaming_llm=False`) retain full backward compatibility without touching frozen Phase 3C.3/3C.4A/3C.4E flows.
7. Two additional bugs discovered and hardened cleanly:
   - [voice_model_qualification.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voice_model_qualification.py): awaited async `on_spoken_delta` callbacks cleanly for bounded-queue backpressure.
   - [openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py): finalized incomplete SSE settlements cleanly inside `execute_stream`'s `finally:` block on `GeneratorExit` / `CancelledError` (`aclose()` on barge-in) so reservations never stay dangling.

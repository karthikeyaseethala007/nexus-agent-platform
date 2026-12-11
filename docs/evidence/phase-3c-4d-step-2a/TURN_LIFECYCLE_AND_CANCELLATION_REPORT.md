# Phase 3C.4D Step 2A: Turn Lifecycle, Concurrency & Cancellation Report

**Date:** `2026-11-28`

---

## 1. Concurrent Turn Lifecycle

Inside `_execute_streaming_voice_turn` ([livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py)):
- `_llm_producer` streams SSE deltas -> `ClauseSpeechChunker` -> bounded `clause_queue` (`maxsize=max_clause_queue_size`) alongside `_staleness_flusher`.
- `_tts_consumer` waits for Clause #0 (avoiding unnecessary TTS sockets if pre-dispatch LLM ceiling fails or turn is cancelled before Clause #0), then runs `_drain_clause_to_tts_session` concurrently with `tts_session.receive_chunks()` -> `AudioStreamingPipeline` -> `LiveKitVoiceEngineBridge`.

---

## 2. Cancellation, Disconnect, Tool Calls & Backpressure

- **Cancellation propagation:** `turn_cancel.cancel()` interrupts `VoiceStreamingTurnAdapter` via `asyncio.wait(..., FIRST_COMPLETED)`, closes `stream_gen.aclose()` deterministically (settling partial SSE streams as `SettlementStatus.UNKNOWN` retaining budget), calls `chunker.cancel()`, wakes any blocked queue consumer with a terminal `None` sentinel, and sends upstream TTS cancel (`{"context_id": ..., "cancel": true}` / `ws.close()`).
- **Hung shutdown / disconnect:** Shutdown cancels active turn tasks and closes WebSockets/bridges within `shutdown_timeout_sec` (`0.15s` tested with `hang=True` AudioSource completing in `< 0.8s`).
- **Backpressure:** Bounded `clause_queue` (`maxsize=1` tested under slow `15ms/frame` `AudioSource`) throttles LLM delta emission cleanly without unbounded memory accumulation.
- **Tool-call & reasoning exclusion (§8):** Assistant `reasoning_details` and partial `tool_calls` JSON/IDs never enter `ClauseSpeechChunker`; any already-spoken safe assistant preamble finishes naturally while `requested_tool_call_ids` are recorded cleanly with zero automatic external tool execution.

# Phase 3C.4D Step 2A: Initial Baseline & Source Audit

**Date:** `2026-11-28`  
**Authorization:** Phase 3C.4D Step 2A only (offline incremental worker streaming & clause-chunker integration; zero external provider calls, zero spend, live flags disabled).

---

## 1. Audited Files & Exact Pre-Edit Findings

1. **Worker Integration ([livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py)):**
   - Pre-edit SHA-256: `84342299ae459047afbe349085febe990aaebe4c8cc8309f794eebec3cc82d16`
   - Previously blocked in `_invoke_llm` (`execute_chat_with_fallback`) until full `ChatResponse` completed before calling `tts.synthesize_stream`.
2. **TTS Adapters & Contracts ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py), [elevenlabs_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py), [interfaces.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/interfaces.py), [contracts.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py)):**
   - `StreamingTTSEngine.synthesize_stream` only accepts a frozen complete `SpeechGenerationRequest.text: str`.
   - Neither `CartesiaStreamingTTS` nor `ElevenLabsStreamingTTS` previously exposed an incremental multi-clause session, though ElevenLabs `/stream-input` already sends BOS + `try_trigger_generation` + `{"text": ""}` EOS on one WebSocket and Cartesia supports shared-`context_id` WebSocket streaming.
3. **Guarded OpenRouter Accounting & Streaming Harness ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py), [voice_model_qualification.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voice_model_qualification.py)):**
   - `VoiceStreamingTurnAdapter` wraps `GuardedOpenRouterRuntime.execute_stream`, excluding `reasoning_details` and `tool_calls` from `delta_text`.
4. **Frozen Phase 3C.4E Generation Fencing ([livekit_bridge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_bridge.py), [egress_gate.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/egress_gate.py)):**
   - Monotonic `utterance_epoch` fencing, `MediaEgressGate`, and serialized `trigger_barge_in` pre/post-drain clearing verified and kept unmodified.
5. **Protected Phase 3B Files:**
   - Baseline SHA-256 digests recorded for `model_adapters.py`, `model_manager.py`, `pricing_catalogue.py`, `model_persistence.py`, `livekit_worker.py`, `livekit_agent.py`, `egress_gate.py`, and `session.py`. Zero protected files modified.

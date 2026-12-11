# Phase 3C.4D Step 2A: TTS Incremental Input Compatibility Report

**Date:** `2026-11-28`

---

## 1. Contract Audit & Additive Single-Connection Design

- Existing `StreamingTTSEngine.synthesize_stream` ([interfaces.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/interfaces.py)) takes an immutable `SpeechGenerationRequest.text: str` (`ConfigDict(frozen=True)`) per WebSocket connection and cannot accept incremental text chunks directly.
- We preserved `synthesize_stream` verbatim for backward compatibility and added an additive `IncrementalTTSSession` abstract session interface (`send_text`, `end_input`, `receive_chunks`, `cancel`, `close`).

---

## 2. Adapter Findings

| Adapter | Single-Session Protocol Implemented | Cancellation Semantics Preserved | Verification Evidence Level |
| :--- | :--- | :--- | :--- |
| **`ElevenLabsStreamingTTS`** ([elevenlabs_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py)) | `ElevenLabsIncrementalTTSSession`: connects `/stream-input?output_format=pcm_<rate>` once, sends BOS once, sends `{"text": clause + " ", "try_trigger_generation": true}` per clause, then `{"text": ""}` EOS. | `cancel()` immediately halts delivery and closes WebSocket (`ws.close()`), matching existing `synthesize_stream` behavior. | Native `/stream-input` wire protocol verified offline via injected `_FakeTTSWS` (`1` socket opened per multi-clause turn). **Not tested live yet.** |
| **`CartesiaStreamingTTS`** ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py)) | `CartesiaIncrementalTTSSession`: opens 1 WebSocket with shared `context_id`, sends completed clauses with `"continue": true`, flushes EOS with `"transcript": ""` & `"continue": false`. | `cancel()` sends `{"context_id": ..., "cancel": true}` upstream and closes socket cleanly. | Offline-verified envelope via injected `_FakeTTSWS` & loopback SFU test (`1` socket per turn). **Multi-message `continue: true` behavior against live Cartesia Cloud awaits authorized live Step 2B/3 testing (`NOT TESTED LIVE`).** |
| **Other `StreamingTTSEngine`s without `open_incremental_session`** | Explicit `CLAUSE_SCOPED_SYNTHESIZE_STREAM` worker path iterates completed `ClauseChunk`s only (never per-token). | `CancellationContext` passed cleanly per clause call. | Fallback path verified cleanly via interface contract. |

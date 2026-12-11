# Nexus Agent Platform — Phase 3C.2: Deepgram Streaming STT Adapter Report

**Source Module:** [`deepgram_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py)

---

## 1. Evidence Classification Summary

- **Implemented:** `DeepgramStreamingSTT` implementing `StreamingSTTEngine`, `Authorization: Token` header auth, `linear16` WSS URL generation, bounded receive queue, stale-callback cancellation guard, PII redaction, and `CloseStream` teardown.
- **Unit-tested:** Verified in [`test_phase3c2_voice_engine_adapters.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c2_voice_engine_adapters.py) (`test_deepgram_streaming_stt_headers_redaction_and_cancel`, `test_deepgram_cancel_blocks_stale_callbacks_and_missing_creds`).
- **Mocked:** WebSocket transport replaced by `FakeWebSocketConnection`.
- **Integration-tested / Not tested:** Live WebSocket connectivity to `wss://api.deepgram.com/v1/listen` NOT tested.
- **Requires external approval:** Paid Deepgram API execution (`REAL_PROVIDER_BENCHMARKS_ENABLED=true` + credential provisioning) and commercial DPA sign-off.

---

## 2. Verified Protocol Support

- **Sample Rates:** `8000`, `16000`, `24000`, `48000` Hz mono `PCM_S16LE` (`encoding=linear16`, `channels=1`). Invalid rates raise `SpeechValidationError`.
- **Streaming & Endpointing:** Genuine bidirectional WebSocket streaming (`interim_results=true`, `punctuate`, `endpointing=<ms>`, `vad_events=true`, optional `utterance_end_ms`, `speech_final` mapped to `SpeechRecognitionResult.end_of_turn`, and `UtteranceEnd` handled as final end-of-turn).
- **Authentication:** `Authorization: Token <key>` sent solely in WebSocket HTTP upgrade headers. Missing keys fail closed with `SpeechUnauthorizedError`.
- **Cancellation & Stale Callback Guard:** `_receive_loop` checks `state.cancellation.is_cancelled` before queueing, and `stream_results` checks cancellation before yielding; `close_stream` cancels the background reader task cleanly, sends `{"type": "CloseStream"}`, and closes the socket within `close_timeout_sec`.
- **Safety & Privacy:** All received transcript strings pass through `redact_transcript_for_telemetry()` (`[REDACTED_EMAIL]`, etc.) before yielding or logging, and raw audio bytes are never logged. Bounded `asyncio.Queue(maxsize=128)` raises `SpeechBackpressureError` on consumer stall.

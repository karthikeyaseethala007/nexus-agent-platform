# Nexus Agent Platform — Phase 3C.2: Cartesia Streaming TTS Adapter Report

**Source Module:** [`cartesia_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py)  
**Shared Framing Helper:** [`pcm_framing.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/pcm_framing.py)

---

## 1. Evidence Classification Summary

- **Implemented:** `CartesiaStreamingTTS` implementing `StreamingTTSEngine` with incremental `PCM16FrameAccumulator` chunk emission, TTFA/RTF measurement, upstream JSON cancel dispatch, timeout fencing, and concurrency caps.
- **Unit-tested:** Verified in [`test_phase3c2_voice_engine_adapters.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c2_voice_engine_adapters.py) (`test_cartesia_incremental_streaming_ttfa_rtf_and_cancel`, `test_cartesia_timeout_and_error_fail_closed`).
- **Mocked:** WebSocket connection injected via `FakeWebSocketConnection`.
- **Integration-tested / Not tested:** Live WebSocket connection to `wss://api.cartesia.ai/tts/websocket` NOT tested.
- **Requires external approval:** Authorized paid benchmark run (`REAL_PROVIDER_BENCHMARKS_ENABLED=true`) and Cartesia commercial DPA review.

---

## 2. Streaming, Cancellation & Safety Semantics

- **Genuine Incremental Delivery:** Incoming binary PCM16 frames (or base64 `data` fields) are sliced immediately by `PCM16FrameAccumulator` into `20 ms` `PCM_S16LE` frames as packets arrive—no whole-utterance synthesis buffering. `ttfa_ms` is recorded on the very first emitted `20 ms` audio chunk; `processing_time_ms` and `rtf` are reported on `is_final=True`.
- **Genuine Upstream Cancellation:** When `CancellationContext.cancel()` triggers during synthesis, `CartesiaStreamingTTS` immediately exits the receive loop, transmits `{"context_id": context_id, "cancel": True}`, records cancellation completion latency, clears local buffers (`max_buffer_bytes=262144`), and closes the WebSocket.
- **Format & Auth Discipline:** Rejects non-`PCM_S16LE`, multi-channel, or unsupported sample rates (`not in (8000, 16000, 24000, 48000)`) with `SpeechValidationError`. Sends `X-API-Key` and `Cartesia-Version` strictly in headers (never URL query strings).
- **Saturation & Timeouts:** Enforces `max_concurrent_streams` (`SpeechBackpressureError`) and `request.timeout_ms` via `asyncio.wait` racing socket receive against cancellation (`SpeechTimeoutError`).

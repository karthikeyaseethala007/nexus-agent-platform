# Nexus Agent Platform — Phase 3C.2: ElevenLabs Streaming TTS Adapter Report

**Source Module:** [`elevenlabs_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py)

---

## 1. Evidence Classification Summary

- **Implemented:** `ElevenLabsStreamingTTS` implementing `StreamingTTSEngine` with explicit `output_format=pcm_<rate>` negotiation, incremental `PCM16FrameAccumulator` framing, TTFA/RTF calculation, socket-close cancellation, and error normalization.
- **Unit-tested:** Verified in [`test_phase3c2_voice_engine_adapters.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c2_voice_engine_adapters.py) (`test_elevenlabs_explicit_pcm_negotiation_and_cancel_closes_socket`).
- **Mocked:** WebSocket transport injected via `FakeWebSocketConnection`.
- **Integration-tested / Not tested:** Live WebSocket connection to `wss://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream-input` NOT tested.
- **Requires external approval:** Paid benchmark authorization (`REAL_PROVIDER_BENCHMARKS_ENABLED=true`) and ElevenLabs DPA/commercial review.

---

## 2. Protocol Remediation & Cancellation Nuance

- **Phase 3B Protocol Defect Fixed in Phase 3C.2:** Phase 3B `elevenlabs_tts.py` omitted `output_format` in the WebSocket query string (causing ElevenLabs `/stream-input` to default to compressed MP3 `mp3_22050_32` while mislabeling chunks `pcm_s16le`). `ElevenLabsStreamingTTS.build_ws_url()` explicitly enforces `output_format=pcm_16000` or `output_format=pcm_24000`, and explicitly rejects unsupported rates (`8000`, `48000`) via `SpeechValidationError`.
- **Downstream Delivery Stop vs. Upstream Generation Stop (Explicitly Documented):**
  - ElevenLabs single-context `/stream-input` WebSockets do **not** provide a per-context `"cancel": true` JSON control message like Cartesia (`supports_mid_stream_cancel=False` declared in `capabilities()`).
  - Therefore, when `CancellationContext` fires, `ElevenLabsStreamingTTS` stops yielding downstream audio frames **immediately** AND deterministically closes the underlying WebSocket (`await ws.close()`) so upstream synthesis cannot continue streaming over an orphaned connection.

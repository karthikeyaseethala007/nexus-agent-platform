# Nexus Agent Platform — Phase 3C.2: Provider Capability Matrix

**Date:** `2026-11-27`  
**Scope:** Exact declared capabilities across Nexus Phase 3C.2 speech adapters and isolated VoiceStudio boundary.

---

## 1. Evidence Status Legend

- **Implemented:** Present in `poc/voice-agent/src/voice_engine/`.
- **Unit-tested:** Verified with injected deterministic transports & synthetic PCM16 fixtures (`tests/test_phase3c2_voice_engine_adapters.py`).
- **Integration-tested:** Verified with local PostgreSQL 16.16 RLS (`tests/test_phase3c2_postgres_persistence.py`).
- **Mocked:** External provider WebSockets & LiveKit native audio hardware streams replaced with deterministic test doubles.
- **Not tested:** Live network connections to Deepgram, Cartesia, ElevenLabs, LiveKit SFU media server, or local neural model weights.
- **Requires external approval:** Real paid API qualification (`REAL_PROVIDER_BENCHMARKS_ENABLED=true`), staging/production rollout, commercial legal clearance.

---

## 2. Capabilities Comparison Table

| Dimension | `DeepgramStreamingSTT` | `CartesiaStreamingTTS` | `ElevenLabsStreamingTTS` | `VoiceStudioCompatibilityAdapter` |
| :--- | :--- | :--- | :--- | :--- |
| **`engine_id`** | `deepgram-nova3` | `cartesia-sonic3` | `elevenlabs-turbo-v2_5` | Disabled by default (`voxcpm2` etc. optional offline) |
| **Operations** | `STREAMING_STT` | `STREAMING_TTS` | `STREAMING_TTS` | `OFFLINE_TTS`, `OFFLINE_TRANSCRIBE`, admin-only `VOICE_CLONE` / `VOICE_DESIGN` |
| **Native Rate (Hz)** | `16000` | `24000` | `24000` | Backend-dependent (`24000`) |
| **Supported Sample Rates (Hz)** | `8000, 16000, 24000, 48000` | `8000, 16000, 24000, 48000` | `16000, 24000` | `24000` (local engine dependent) |
| **Internal PCM16 Encoding** | `pcm_s16le` (`linear16`) | `pcm_s16le` (`raw` container) | `pcm_s16le` (`output_format=pcm_<rate>`) | `audio/wav` or `pcm16` over `/ws/tts` |
| **True Streaming** | Yes (bidirectional WSS) | Yes (incremental SSM WSS frames) | Yes (scheduled WSS chunk generation) | Only `MLXAudioBackend` (single-slot mutex); others sentence-buffered |
| **Upstream Cancellation** | `{"type": "CloseStream"}` + socket close | Genuine per-context JSON `{"context_id": ..., "cancel": true}` + close | Stop downstream yield + socket close (no JSON cancel frame on `/stream-input`) | WebSocket disconnect only |
| **Max Concurrent Streams (Adapter Default)** | `8` (configurable) | `8` (configurable) | `8` (configurable) | `1` (matches upstream `_native_pcm_lock`) |
| **Auth Header** | `Authorization: Token <key>` | `X-API-Key` + `Cartesia-Version` | `xi-api-key` | `Authorization: Bearer <secret>` (`len >= 32`, loopback blocked) |
| **License Status** | `CLEARED_FOR_COMMERCIAL_REVIEW` (vendor terms/DPA req.) | `CLEARED_FOR_COMMERCIAL_REVIEW` (vendor terms/DPA req.) | `CLEARED_FOR_COMMERCIAL_REVIEW` (vendor terms/DPA req.) | `RESTRICTED` (`AGPL-3.0` app + unreviewed/NC weights) |
| **Live Verification Status** | **Implemented / Unit-tested (Mocked WSS) / Not tested live** | **Implemented / Unit-tested (Mocked WSS) / Not tested live** | **Implemented / Unit-tested (Mocked WSS) / Not tested live** | **Implemented / Unit-tested (Mocked) / Not installed** |

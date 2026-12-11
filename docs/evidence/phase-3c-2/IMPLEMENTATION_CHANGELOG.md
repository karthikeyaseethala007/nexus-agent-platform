# Nexus Agent Platform — Phase 3C.2: Implementation Changelog

**Date:** `2026-11-27`  
**Phase 3B Integrity Check:** ZERO Phase 3B files (`src/core/*`, `src/speech/*`, `src/telephony/*`, `src/web/*`, `pyproject.toml`, `requirements.txt`) were modified.

---

## 1. Added Modules (`poc/voice-agent/src/voice_engine/`)

| File | Why Changed / Added |
| :--- | :--- |
| [`__init__.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/__init__.py) | Updated exports to include Phase 3C.2 provider adapters, pipeline, LiveKit bridge, PostgreSQL repositories, metrics exporter, and benchmark runner. |
| [`provider_adapters.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/provider_adapters.py) | Shared async WebSocket transport Protocol/connector, fail-closed credential resolution, scrubbed error normalization, PCM16 output validation, and explicit registry registration helper. |
| [`pcm_framing.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/pcm_framing.py) | Incremental `PCM16FrameAccumulator` slicing arriving stream bytes into `20 ms` PCM16 frames without full-utterance buffering. |
| [`deepgram_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py) | `DeepgramStreamingSTT` implementing `StreamingSTTEngine` (`/v1/listen`, `Authorization: Token` header, interim/endpointing results, cancellation guard, PII redaction, bounded receive queue). |
| [`cartesia_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py) | `CartesiaStreamingTTS` implementing `StreamingTTSEngine` (`X-API-Key` header, incremental binary/base64 PCM16 streaming, TTFA/RTF, upstream `{"cancel": true}`, concurrency & timeout fences). |
| [`elevenlabs_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py) | `ElevenLabsStreamingTTS` implementing `StreamingTTSEngine` (`xi-api-key` header, explicit `output_format=pcm_<rate>` URL negotiation fixing Phase 3B MP3 mismatch, incremental PCM16 streaming, socket-close cancellation). |
| [`audio_streaming.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/audio_streaming.py) | `AudioStreamingPipeline`: PCM16 normalization, `MuLawCodec` / `BandLimitedAudioResampler` resampling, bounded queues, sequence/fencing enforcement, utterance barge-in isolation, bounded close timeout. |
| [`livekit_bridge.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_bridge.py) | `LiveKitVoiceEngineBridge` integrating `AudioStreamingPipeline` with Phase 3B `MediaEgressGate` and LiveKit `AudioSource` port without weakening egress fencing. |
| [`migrations/001_voice_consent_records.sql`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/migrations/001_voice_consent_records.sql) | Additive PostgreSQL DDL creating `voice_consent_records` with `ENABLE`/`FORCE ROW LEVEL SECURITY` and `nexus_app` grants. |
| [`postgres_persistence.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/postgres_persistence.py) | `apply_voice_engine_migrations`, RLS-enforced `PostgresVoiceConsentRepository`, and `PostgresSessionOwnershipValidator` bridged to `telephony_stream_reservations`. |
| [`metrics_exporter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/metrics_exporter.py) | `VoiceEngineMetricsExporter` + singleton `get_voice_engine_metrics_exporter()` exporting bounded-label metrics alongside `GLOBAL_METRICS`. |
| [`benchmark_runner.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/benchmark_runner.py) | Opt-in qualification benchmark runner failing closed by default (`REAL_PROVIDER_BENCHMARKS_ENABLED=false`). |

---

## 2. Added Tests (`tests/`)

| File | Why Added |
| :--- | :--- |
| [`test_phase3c2_voice_engine_adapters.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c2_voice_engine_adapters.py) | Isolated unit tests across Deepgram, Cartesia, ElevenLabs, registry fail-closed behavior, `AudioStreamingPipeline`, `LiveKitVoiceEngineBridge` + `MediaEgressGate`, `VoiceEngineMetricsExporter`, and benchmark opt-in gate (`9 passed`). |
| [`test_phase3c2_postgres_persistence.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c2_postgres_persistence.py) | PostgreSQL 16.16 integration tests verifying additive migration, `nexus_app` identity, RLS cross-tenant blocks, atomic consent revocation, and `PostgresSessionOwnershipValidator` fencing (`2 passed`). |

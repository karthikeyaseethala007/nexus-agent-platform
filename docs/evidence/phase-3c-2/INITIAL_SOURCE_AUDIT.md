# Nexus Agent Platform — Phase 3C.2: Initial Source Audit

**Audit Date:** `2026-11-27`  
**Audit Scope:** Read-only inspection of Phase 3B, Phase 3C.1, pinned SDK dependencies, LiveKit plugins, PostgreSQL schema/RLS/fencing persistence, and `GLOBAL_METRICS` prior to creating any Phase 3C.2 source or test files.  
**Protected Modules Policy (§2 & §3):** Zero Phase 3B files (`core/auth.py`, `core/kms.py`, `core/observability.py`, `core/schema_migrations.py`, `core/livekit_agent.py`, `speech/*.py`, `telephony/*.py`) will be edited. All Phase 3C.2 capabilities will be implemented additively under `poc/voice-agent/src/voice_engine/`.

---

## 1. Repository State & Pinned SDK Verification

Inspected `poc/voice-agent/.venv` (`Python 3.14.6`) and [`requirements.lock`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/requirements.lock):

| Package | Installed in `.venv` | Pinned in `requirements.lock` | Actual Transport Used by Nexus |
| :--- | :--- | :--- | :--- |
| `deepgram-sdk` | `NOT_INSTALLED` | Not present | Direct `websockets==17.4` WSS client or `livekit-plugins-deepgram==1.8.13` |
| `cartesia` | `NOT_INSTALLED` | Not present | Direct `websockets==17.4` WSS client or `livekit-plugins-cartesia==1.8.13` |
| `elevenlabs` | `NOT_INSTALLED` | Not present | Direct `websockets==17.4` WSS client or `livekit-plugins-elevenlabs==1.8.13` |
| `livekit` / `livekit-agents` / `livekit-api` | `1.2.1` / `1.8.13` / `1.2.3` | Matching | Native WebRTC FFI (`rtc.AudioFrame`, `rtc.AudioResampler`, `RoomService`) |
| `websockets` / `aiohttp` / `httpx` | `17.4` / `3.14.5` / `0.28.1` | Matching | Async WebSocket/HTTP transports |
| `psycopg` / `psycopg-pool` | `3.3.9` / `N/A (lock: 3.3.3)` | `3.3.9` / `3.3.3` | PostgreSQL 16.16 local instance reachable at `127.0.0.1:5433` |
| `pydantic` / `psutil` | `2.14.4` / `7.2.2` | Matching | Pydantic v2 contract validation & process RSS sampling |
| `prometheus-client` | `NOT_INSTALLED` | `0.26.0` | Custom thread-safe `NexusMetricsRegistry` (`GLOBAL_METRICS`) in [`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/observability.py) |

---

## 2. Audit of Existing Phase 3B Speech Implementations (`poc/voice-agent/src/speech/`)

### 2.1 `BaseSTT` & `BaseTTS` ([`base.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/base.py)) & [`factory.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/factory.py)
- `BaseSTT` (`initialize`, `push_audio`, `stream_results`, `close`) and `BaseTTS` (`initialize`, `synthesize_stream`, `interrupt`, `close`) accept raw bytes/text without `tenant_id`, `session_id`, `correlation_id`, `CancellationContext`, `SpeechEngineCapabilities`, or sample-rate/alignment guarantees.
- `factory.py` enforces `cfg.strict_mode` blocking `MockSTT` / `MockTTS` in staging/production, but has no Phase 3C.1 `SpeechEngineRegistry` or license-status validation.

### 2.2 `DeepgramSTT` ([`deepgram_stt.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/deepgram_stt.py)) & `livekit-plugins-deepgram 1.8.13`
- **Actual Wire Streaming:** **Genuine real-time bidirectional WebSocket streaming** (`wss://api.deepgram.com/v1/listen`), NOT buffered simulation. Sends raw `linear16` binary audio frames and receives streaming JSON transcripts.
- **Auth:** `Authorization: Token <api_key>` HTTP upgrade header (never URL query parameter).
- **Capabilities Verified:** Interim results (`interim_results=true`), punctuation (`punctuate`), `endpointing=<ms>`, `is_final`, `speech_final` -> `end_of_turn`. `livekit.plugins.deepgram.STT.capabilities` confirms `streaming=True, interim_results=True, aligned_transcript='word', offline_recognize=True`. SDK constants in `livekit.plugins.deepgram.stt` show control frames `_KEEPALIVE_MSG`, `_FINALIZE_MSG`, and `_CLOSE_MSG` (`{"type": "CloseStream"}`).
- **Observed Gaps for Phase 3C.2 `DeepgramStreamingSTT`:**
  1. Unbounded `asyncio.Queue()` in Phase 3B `DeepgramSTT` -> Phase 3C.2 must enforce bounded receive queue & backpressure.
  2. No `CancellationContext` check inside receive/stream loops -> stale callbacks could still deliver results after cancellation.
  3. No explicit sequence numbering, session/tenant binding, per-op timeout normalization, or scrubbed exception messages (`ConnectionError(f"... {e}")` must be normalized without exposing secret fragments).
  4. `sample_rate` not validated strictly against supported rates (`8000`, `16000`, `24000`, `48000` PCM16).

### 2.3 `CartesiaTTS` ([`cartesia_tts.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/cartesia_tts.py)) & `livekit-plugins-cartesia 1.8.13`
- **Actual Wire Streaming:** **Genuine incremental chunk WebSocket streaming** (`wss://api.cartesia.ai/tts/websocket?cartesia_version=...`), NOT full-utterance slicing. Supports `pcm_s16le` raw container binary frames and base64 `data` frames correlated via `context_id`, terminated by `done: true`.
- **Auth:** Headers `X-API-Key` and `Cartesia-Version` (`2024-06-10` in Phase 3B; `2025-04-16` in `livekit-plugins-cartesia 1.8.13`) — API key kept out of query string.
- **Provider Cancellation:** **Native per-context cancellation supported** via WebSocket JSON `{"context_id": context_id, "cancel": true}` plus WebSocket close on session shutdown. `livekit.plugins.cartesia.TTS.capabilities` reports `streaming=True, aligned_transcript=True`.
- **Observed Gaps for Phase 3C.2 `CartesiaStreamingTTS`:**
  1. Phase 3B silently returns (`return` without raising) if disconnected (`if not self.is_connected or not self._ws: return`) -> must fail closed (`SpeechProviderFailureError`).
  2. No TTFA or RTF telemetry emission, no bounded output buffering/backpressure, no timeout enforcement on `ws.recv()`, and no explicit rejection of unsupported sample rates/encodings (`encoding` restricted to `pcm_s16le`).

### 2.4 `ElevenLabsTTS` ([`elevenlabs_tts.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/elevenlabs_tts.py)) & `livekit-plugins-elevenlabs 1.8.13`
- **Actual Wire Streaming:** **Genuine token/chunk WebSocket streaming** (`wss://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream-input?model_id=...`), NOT local file buffering. Sends BOS packet (`text: " "`, `voice_settings`, `chunk_length_schedule`), text chunk + `try_trigger_generation: True`, and EOS (`{"text": ""}`).
- **Auth:** Header `xi-api-key`.
- **CRITICAL WIRE FORMAT DEFECT DISCOVERED IN PHASE 3B `elevenlabs_tts.py`:**
  - `elevenlabs_tts.py:L41` omits `output_format` from the WebSocket URL query string (`?model_id={self.model_id}`), whereas `livekit.plugins.elevenlabs.tts` explicitly sets `output_format=...` (e.g. `pcm_24000`, `pcm_16000`) and documents `_DefaultEncoding = "mp3_22050_32"`! Without `output_format=pcm_<rate>`, ElevenLabs' `/stream-input` returns MP3 frames while `elevenlabs_tts.py:L106` mislabels them as `format="pcm_s16le"`.
  - Phase 3C.2 `ElevenLabsStreamingTTS` MUST explicitly negotiate `output_format=pcm_<sample_rate>` (`pcm_16000` / `pcm_22050` / `pcm_24000` / `pcm_44100` — mapped to internal PCM16 rates `16000`/`24000` or rejected explicitly if unsupported).
- **Provider Cancellation Nuance:** On ElevenLabs single-context `/stream-input` WebSockets, there is no per-context `"cancel": true` control frame (unlike Cartesia, or ElevenLabs `multi-stream-input` `close_context`). Calling `interrupt()` locally sets `_interrupted = True` (stopping **downstream audio delivery** immediately), whereas **stopping upstream model generation** on `/stream-input` requires closing the WebSocket connection. Phase 3C.2 `ElevenLabsStreamingTTS` will stop downstream delivery immediately AND close/reset the WebSocket on mid-stream cancel so upstream generation cannot keep billing/streaming on a stale socket.

---

## 3. Resampling, LiveKit Runtime, Fencing, PostgreSQL RLS & Metrics

1. **Audio Conversion & Resampling ([`codecs.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/codecs.py), [`audio_converter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/audio_converter.py)):**
   - Pure-Python `MuLawCodec`, `LinearAudioResampler`, and `BandLimitedAudioResampler` (windowed-sinc) handle 8kHz–48kHz PCM16 conversions without external GPL codecs.
   - `AudioConverter` wraps `livekit.rtc.AudioFrame` and `rtc.AudioResampler` when LiveKit native frames are used.
2. **LiveKit Runtime & Media Egress Fence ([`livekit_agent.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/livekit_agent.py), [`egress_gate.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/egress_gate.py)):**
   - `LiveKitVoiceAgent` protects track publish, `audio_source.capture_frame(frame)`, and `publish_data(...)` through `self.publication_gate` (`MediaEgressGate`) using `fencing_generation` and `generation_validator`. Barge-in flushes `audio_source.clear_queue()` and cancels active tasks.
3. **PostgreSQL Persistence, RLS & Fencing ([`schema_migrations.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/schema_migrations.py), [`persistence.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/persistence.py)):**
   - `PostgresTelephonyRepository` connects via `nexus_app` (non-superuser, `NOBYPASSRLS`) and sets `SELECT set_config('app.current_tenant_id', %s, true)` inside transactions + `RESET ALL;` cleanup.
   - All tenant tables (`telephony_call_sessions`, `telephony_stream_reservations`, etc.) enforce `ENABLE` + `FORCE ROW LEVEL SECURITY`.
   - `validate_stream_ownership(...)` checks `owner_id`, `fencing_generation`, `state = 'ACTIVE'`, `lease_expires_at > now`, and `takeover_state` (`EVICTION_CONFIRMED` / `ACTIVE_NEW`), failing closed on DB exceptions.
   - **No durable `voice_consent_records` table exists yet** (`telephony_call_sessions` only stores call-level `recording_consent_state`). Phase 3C.2 requires an additive `voice_consent_records` migration with `FORCE ROW LEVEL SECURITY` + `nexus_app` grants.
4. **Metrics (`GLOBAL_METRICS` in [`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/observability.py)):**
   - Uses `NexusMetricsRegistry` (`MetricCounter`, `MetricGauge`, `MetricHistogram`) with `export_prometheus_text()` iterating explicit registry lists.
   - Because Phase 3B files must not be modified, `metrics_exporter.py` will both update matching existing `GLOBAL_METRICS` series (`audio_frame_duration_seconds`, `barge_in_latency_seconds`, `audio_buffer_depth_frames`, `active_sessions`, `errors_total`, `unauthorized_access_total`) AND expose a process-singleton idempotent Prometheus exporter for Phase 3C.2 histograms/counters/gauges (`ttfa`, `stt_latency`, `llm_ttft`, `turn_latency`, `rtf`, `cancellation_latency`, `provider_streams`, `queue_depth`, `timeouts`, `backpressure`, `saturation`, `memory_mb`, `gpu_memory_mb`) using strictly bounded labels (`provider`, `operation`, `result`) — never raw `tenant_id`, transcripts, audio bytes, or credentials.

---

## 4. Exact Proposed Phase 3C.2 File Set (`poc/voice-agent/src/voice_engine/` + Additive Migration)

All new files respect Phase 3B immutability:
1. `poc/voice-agent/src/voice_engine/provider_adapters.py` — Shared async WebSocket/session transport protocols, credential resolution, explicit error normalization, and additive registration helpers for `SpeechEngineRegistry`.
2. `poc/voice-agent/src/voice_engine/deepgram_adapter.py` — `DeepgramStreamingSTT` implementing `StreamingSTTEngine`.
3. `poc/voice-agent/src/voice_engine/cartesia_adapter.py` — `CartesiaStreamingTTS` implementing `StreamingTTSEngine`.
4. `poc/voice-agent/src/voice_engine/elevenlabs_adapter.py` — `ElevenLabsStreamingTTS` implementing `StreamingTTSEngine`.
5. `poc/voice-agent/src/voice_engine/audio_streaming.py` — Hardened `AudioStreamingPipeline` (PCM16 normalization, documented resampling via `BandLimitedAudioResampler`, bounded queues, stale fencing rejection, duplicate/out-of-order rejection, barge-in flush, timeout cleanup).
6. `poc/voice-agent/src/voice_engine/livekit_bridge.py` — `LiveKitVoiceEngineBridge` linking `NexusVoiceRuntime` / `AudioStreamingPipeline` with `MediaEgressGate` and injected/native LiveKit track & frame interfaces.
7. `poc/voice-agent/src/voice_engine/postgres_persistence.py` — Additive `VOICE_ENGINE_MIGRATION_SQL` (`voice_consent_records` table + FORCE RLS + `nexus_app` grants), `PostgresVoiceConsentRepository`, and `PostgresSessionOwnershipValidator` backed by `telephony_stream_reservations` / `PostgresTelephonyRepository`.
8. `poc/voice-agent/src/voice_engine/metrics_exporter.py` — `VoiceEngineMetricsExporter` bridging `VoiceObservabilityCollector` + `GLOBAL_METRICS` with bounded labels and idempotent singleton collector registration.
9. `poc/voice-agent/src/voice_engine/benchmark_runner.py` — Opt-in qualification runner (`REAL_PROVIDER_BENCHMARKS_ENABLED=false` default, failing closed unless explicitly enabled + valid credentials injected).
10. `tests/test_phase3c2_voice_engine_adapters.py` & `tests/test_phase3c2_postgres_persistence.py` — Isolated unit & local PostgreSQL integration tests.

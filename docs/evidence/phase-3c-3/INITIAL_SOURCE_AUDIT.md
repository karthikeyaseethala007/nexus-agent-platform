# Nexus Agent Platform — Phase 3C.3: Initial Source Audit

**Audit Date:** `2026-11-27`  
**Audit Scope:** Read-only inspection of LiveKit worker entrypoint, `LiveKitVoiceAgent`, `ModelManager`, `MediaEgressGate`, PostgreSQL ownership validator, and Phase 3C.2 voice-engine adapters prior to editing any source or test file.  
**Protected Phase 3B Policy (§10):** All existing Phase 3B modules (`src/core/*`, `src/speech/*`, `src/telephony/*`, `src/web/*`) remain unmodified. Phase 3C.3 worker integration will live additively inside `poc/voice-agent/src/voice_engine/livekit_worker_integration.py`.

---

## 1. Inspected Components & Exact Lifecycle Hooks

### 1.1 Existing Worker Entrypoint ([`livekit_worker.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/livekit_worker.py))
- `bootstrap_worker_dependencies()` calls `load_and_validate_runtime_config(role="worker")`, initializes `KMSProvider` (`health_check()`), `PostgresModelRepository`, `PostgresTelephonyRepository`, and `ModelManager` (`OpenRouter` adapter required).
- `_extract_verified_tenant_and_agent(ctx, strict_mode)` parses JSON room/job metadata (`tenant_id`, `agent_id`), failing closed if missing or `tenant-default` when `strict_mode=True`.
- `nexus_voice_entrypoint(ctx: JobContext)` currently:
  1. Calls `await ctx.connect(auto_subscribe=agents.AutoSubscribe.AUDIO_ONLY)`.
  2. Instantiates legacy Phase 3B `build_speech_engines` + `LiveKitVoiceAgent`.
  3. Resolves tenant agent configuration via `resolve_authorized_agent_config(...)` ([`agent_config.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/agent_config.py)).
  4. Registers `@ctx.room.on("track_subscribed")`, `@ctx.room.on("disconnected")`, and `@ctx.room.on("participant_disconnected")`, awaiting `wait_disconnect` before `await agent.disconnect()`.
- **Hook Point Identified:** Because `livekit_worker.py` is protected Phase 3B code, Phase 3C.3 implements `LiveKitVoiceEngineWorkerHost` & `LiveKitVoiceEngineWorkerSession` cleanly in `poc/voice-agent/src/voice_engine/livekit_worker_integration.py` accepting the exact same `JobContext` / `Room` lifecycle events (`track_subscribed`, `disconnected`, `participant_disconnected`) and `WorkerRuntimeDependencies` / `ModelManager` / `PostgresTelephonyRepository` interfaces.

### 1.2 Existing `LiveKitVoiceAgent` ([`livekit_agent.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/livekit_agent.py)) & `MediaEgressGate` ([`egress_gate.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/egress_gate.py))
- `LiveKitVoiceAgent` owns `rtc.Room`, `rtc.AudioSource`, `rtc.LocalAudioTrack`, Silero VAD stream, and `self.publication_gate = MediaEgressGate(carrier="livekit", fencing_generation=..., generation_validator=..., strict_mode=...)`.
- `MediaEgressGate.execute("audio_capture", fn)` checks `_is_gate_eligible_locked()` -> `OPEN` state, `session_active_check()`, AND `_generation_valid_locked()` (`generation_validator(fencing_generation)`) BEFORE admitting or dispatching any audio frame.
- On disconnect or fencing loss, `publication_gate.begin_fence(reason)` atomically blocks new admissions (`rejected_before_dispatch=True`) and `close_and_drain()` cancels/drains in-flight sends.
- On barge-in, `audio_source.clear_queue()` flushes queued WebRTC PCM audio immediately.

### 1.3 `ModelManager` Invocation Interface ([`model_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py))
- Synchronous-reply async interface: `await model_manager.execute_chat_with_fallback(ChatRequest(...)) -> ChatResponse`.
- Verified `ChatRequest` fields (`L128-L145`): `messages`, `model_id`, `tenant_id`, `agent_id`, `credential_mode` (`"CENTRAL"` / `"TENANT"`), `request_id`, `is_voice=True`, `executed_tool_call_ids`.
- Verified `ChatResponse` fields (`L148-L161`): `content`, `model_id`, `provider`, `usage`, `cost_usd`, `latency_ms`, `reasoning_details`, `request_id`, `credential_mode`.
- **Important Interface Note:** Phase 3B `ModelManager` exposes `execute_chat_with_fallback` returning a full `ChatResponse` rather than an async token iterator (`stream_chat`). Phase 3C.3 worker integration therefore invokes `execute_chat_with_fallback(ChatRequest(..., is_voice=True))` and records **LLM response/TTFT latency** (`llm_ttft_ms`) cleanly before dispatching into streaming TTS, honoring `CancellationContext` if the turn is interrupted while waiting for LLM completion!

### 1.4 Phase 3C.2 Voice Engine Stack (`poc/voice-agent/src/voice_engine/`)
- `DeepgramStreamingSTT`: Async `open_stream`, `push_frame(AudioInputFrame, cancel)`, `stream_results(session, cancel)` yielding PII-redacted `SpeechRecognitionResult`, deterministic `close_stream`.
- `CartesiaStreamingTTS` / `ElevenLabsStreamingTTS`: Incremental `PCM16FrameAccumulator` `synthesize_stream(req, session, cancel)` yielding `20 ms` `SpeechGenerationChunk`s; Cartesia sends upstream JSON `{"context_id": ..., "cancel": true}`, ElevenLabs stops downstream delivery and closes WebSocket.
- `AudioStreamingPipeline`: Bounded `input_queue` & `output_queue`, `MuLawCodec` / `BandLimitedAudioResampler` PCM16 normalization, monotonic sequence + generation fencing, `flush_on_barge_in()` blacklisting interrupted `utterance_id`s, `close_with_timeout()`.
- `LiveKitVoiceEngineBridge`: Bridges incoming `rtc.AudioFrame` -> `AudioStreamingPipeline` and outbound `AudioOutputFrame` -> `MediaEgressGate.execute("audio_capture", audio_source.capture_frame)`.
- `PostgresSessionOwnershipValidator`: Queries `PostgresTelephonyRepository.validate_stream_ownership(...)` against `telephony_stream_reservations` and fails closed on stale generation / lease expiry / DB outage.
- `VoiceEngineMetricsExporter`: Idempotent singleton via `get_voice_engine_metrics_exporter()` exporting bounded-label metrics (`provider`, `operation`, `result`) cleanly alongside `GLOBAL_METRICS`.

---

## 2. Exact Phase 3C.3 Additive Design Plan

1. **Create `poc/voice-agent/src/voice_engine/livekit_worker_integration.py`:**
   - `LiveKitWorkerIntegrationConfig`: Explicit provider selection (`stt_engine_id`, `tts_engine_id`, `tts_voice_id`, `sample_rate`, queue depths, timeouts, `strict_mode`), zero mock/fallback by default.
   - `LiveKitVoiceEngineWorkerSession`: Binds tenant/agent/session/correlation/fencing identity, resolves optional `AuthorizedAgentConfig` (`resolve_authorized_agent_config`), attaches `PostgresSessionOwnershipValidator` (or injected validator) to `VoiceSessionManager`, `AudioStreamingPipeline`, and `MediaEgressGate`, runs continuous STT consumption -> PII-redacted transcript -> barge-in interruption -> `ModelManager.execute_chat_with_fallback` -> streaming TTS -> `LiveKitVoiceEngineBridge.publish_output_frame`, tracks granular per-stage latency + multi-layer cancellation metrics, and enforces bounded timeout cleanup on disconnect/takeover/lease loss.
   - `LiveKitVoiceEngineWorkerHost`: Worker-level lifecycle host supporting `start()`, `attach_session(...)` / `handle_room_job(...)`, concurrent multi-session isolation, `restart()`, aggregated `health_snapshot()`, and singleton idempotent `VoiceEngineMetricsExporter` wiring.
2. **Update `poc/voice-agent/src/voice_engine/__init__.py` exports** (Phase 3C package only; zero Phase 3B edits).
3. **Create comprehensive isolated + Postgres integration tests:** `tests/test_phase3c3_livekit_worker_e2e.py`.
4. **Produce all 13 Phase 3C.3 evidence deliverables under `docs/evidence/phase-3c-3/`.**

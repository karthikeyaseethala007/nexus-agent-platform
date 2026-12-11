# Nexus Agent Platform — Phase 3C.1: Real-Time Audio & Runtime Contracts

**Source Module:** [`contracts.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py)  
**Validation Framework:** Pydantic v2 (`ConfigDict(frozen=True, extra="forbid")`)

---

## 1. Internal Reference Format & Cross-Provider Rules

- **Internal Reference Encoding:** `AudioEncoding.PCM_S16LE` (`pcm_s16le`, signed 16-bit little-endian linear PCM).
- **Supported PCM Sample Rates:** `8000`, `16000`, `24000`, `48000` Hz (`ALLOWED_PCM_SAMPLE_RATES`).
- **Carrier Boundary Format:** `AudioEncoding.MULAW` (`audio/x-mulaw`) is permitted strictly at `8000 Hz`, `1` channel (`channels=1`). Compressed WAV (`audio/wav`) requires a valid `RIFF....WAVE` header and is restricted to offline batch boundaries.
- **Provider Differences:** Engines must publish exact capabilities via `SpeechEngineCapabilities`; Nexus never assumes every engine shares the same native sample rate, true token-streaming capability, or mid-stream cancel support.

---

## 2. Typed Contract Reference (§4)

| Contract | Purpose | Key Invariants & Bounds |
| :--- | :--- | :--- |
| **`AudioInputFrame`** | Normalized inbound audio frame | `tenant_id` (1..64), `session_id` (1..128), `correlation_id` (1..128), `sequence >= 0`, `timestamp_ns >= 0`, `sample_rate` in `ALLOWED_PCM_SAMPLE_RATES`, `channels` (1..2), `frame_duration_ms` (10..200), byte alignment `len(data) % (2 * channels) == 0`, exact sample count match `(sample_rate * frame_duration_ms) // 1000`, `len(data) <= 65536` bytes (`MAX_INPUT_FRAME_BYTES`), optional `fencing_generation >= 1`. |
| **`AudioOutputFrame`** | Normalized outbound audio frame | Same tenant/session/correlation/generation identity plus `utterance_id`, `is_final`, optional `ttfa_ms`, `frame_duration_ms` (10..500), and max payload `262144` bytes (`MAX_OUTPUT_FRAME_BYTES`). |
| **`SpeechRecognitionResult`** | Normalized STT partial/final result | `tenant_id`, `session_id`, `correlation_id`, `engine_id`, `sequence >= 0`, `timestamp_ns >= 0`, `text` (`<= 16384` chars), `is_final`, `end_of_turn`, `confidence` (`0.0..1.0`), `speech_start_ms`, `speech_end_ms >= speech_start_ms`, `processing_latency_ms`, `error_code`, `cancelled`. |
| **`SpeechGenerationRequest`** | TTS synthesis invocation contract | `tenant_id`, `agent_id`, `session_id`, `correlation_id`, `utterance_id`, `text` (1..4096 chars), `language`, `engine_id`, `voice_id`, `target_sample_rate` in `ALLOWED_PCM_SAMPLE_RATES`, `target_channels` (1..2), `target_encoding == PCM_S16LE`, `stream`, `is_cloned_voice`, `consent_record_id` (required if `is_cloned_voice=True`), `timeout_ms` (100..120000), `allow_fallback` (must be `False`). |
| **`SpeechGenerationChunk`** | Incremental TTS output chunk | Same identity/alignment/payload bounds as output frames (unless `cancelled=True` or `error_code` set, permitting terminal empty metadata chunk), plus `ttfa_ms`, `processing_time_ms`, `rtf`, `cancelled`, `error_code`. |
| **`VoiceSessionContext`** | Immutable session descriptor | `tenant_id`, `agent_id`, `session_id`, `correlation_id`, `principal_id`, `fencing_generation >= 1`, `ownership_authority` (rejects `"process_local_only"`), `lifecycle_state`, `sample_rate`, `channels`, bounded `max_input_queue_frames` (4..2048), `max_output_queue_frames` (4..2048), `recording_consent_id`, `created_at_ns`. |
| **`SpeechEngineCapabilities`** | Static engine feature matrix | `engine_id`, `provider_name`, `is_mock`, `supported_operations`, `native_sample_rate` (must exist in `supported_sample_rates`), `supported_channels`, `supported_encodings`, `supports_true_token_streaming`, `supports_mid_stream_cancel`, `max_concurrent_streams`, `license_status`. |
| **`SpeechEngineHealth`** | Dynamic health & saturation check | `engine_id`, `healthy`, `degraded`, `active_streams`, `max_concurrent_streams`, `queue_depth`, `last_ttfa_ms`, redacted `last_error_code`, `license_cleared_for_env`, `checked_at_ns`. |
| **`CancellationContext`** | Cooperative cancellation token | Thread/asyncio-safe `cancel(reason, requested_by)`, automatic parent -> child propagation, monotonic nanosecond timestamps (`requested_at_ns`, `completed_at_ns`), `cancellation_latency_ms()`, async `wait_cancelled()`. |
| **`SpeechUsageMetrics`** | Redacted observability record | `tenant_id`, `agent_id`, `session_id`, `correlation_id`, `operation`, `engine_id`, `model_id`, `is_mock`, `ttfa_ms`, `stt_latency_ms`, `llm_ttft_ms`, `tts_latency_ms`, `end_to_end_turn_ms`, `rtf`, `cancellation_latency_ms`, `queue_depth`, `memory_mb`, `gpu_memory_mb`, `redacted_transcript_hash`. |

---

## 3. Supporting Policy & Configuration Schemas

- **`VoiceConsentRecord`:** Binds `(tenant_id, consent_record_id, voice_id)` to a speaker attestation hash, `granted_by_principal_id`, `scope`, `outbound_telephony_approved`, and `revoked` / `revoked_at_ns`.
- **`VoiceEngineConfig`:** Schema-validated environment configuration enforcing `allow_explicit_test_mock=False` whenever `commercial_mode=True` or `environment in {"staging", "production"}`, `voicestudio_adapter_enabled=False` by default, and `max_concurrent_sessions_per_tenant <= max_concurrent_sessions_global`.

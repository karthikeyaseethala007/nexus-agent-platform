# Nexus Agent Platform — Phase 3C.1: Speech Engine Adapter Specification

**Source Modules:**  
- [`interfaces.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/interfaces.py)  
- [`session_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/session_manager.py)

---

## 1. Abstract Provider-Independent Contracts

### 1.1 `StreamingSTTEngine`
Implementations MUST support:
- `capabilities() -> SpeechEngineCapabilities`: Declares native sample rate, supported rates/encodings, streaming/cancel capability flags, concurrency limits, `is_mock`, and `license_status`.
- `health() -> SpeechEngineHealth`: Reports readiness, saturation (`active_streams`, `queue_depth`), and license status.
- `open_stream(session, cancellation) -> None`: Allocates bounded per-session stream resources under `stt_timeout_ms`.
- `push_frame(frame, cancellation) -> None`: Validates/ingests `AudioInputFrame`; rejects closed/cancelled streams without silent drop.
- `stream_results(session, cancellation) -> AsyncIterator[SpeechRecognitionResult]`: Emits partial and final results with `is_final` and `end_of_turn` flags.
- `close_stream(session) -> None`: Deterministic session cleanup on normal close, timeout, failure, or takeover fencing loss.

### 1.2 `StreamingTTSEngine`
Implementations MUST support:
- `capabilities() -> SpeechEngineCapabilities` & `health() -> SpeechEngineHealth`.
- `synthesize_stream(request, session, cancellation) -> AsyncIterator[SpeechGenerationChunk]`:
  - Honors `CancellationContext` immediately between/within chunks on barge-in.
  - Reports `ttfa_ms` on first audio chunk and `rtf` on terminal chunk.
  - Emits explicit error chunk (`error_code`) or raises `SpeechProviderFailureError` on provider failure.
- `close() -> None`: Deterministic transport/client cleanup.

---

## 2. Explicit Registration & Zero Silent Fallback Rules

`SpeechEngineRegistry` enforces fail-closed invariants:
1. **No Implicit Fallback:** Calling `get_stt(engine_id)` or `get_tts(engine_id)` with an unregistered `engine_id` immediately raises `SpeechProviderFailureError`. Additionally, `SpeechGenerationRequest(allow_fallback=True)` fails Pydantic validation before any dispatch occurs.
2. **Strict Mock Blocking:** Any engine declaring `capabilities().is_mock == True` raises `SpeechMockProhibitedError` on registration and lookup unless `VoiceEngineConfig.allow_explicit_test_mock == True` in non-commercial dev/test environments (`internal_rd`, `test`, `development`).
3. **License Gate Enforcement:**
   - In `commercial_mode=True`, engines without `LicenseStatus.CLEARED_FOR_COMMERCIAL_REVIEW` fail with `SpeechLicenseBlockedError`.
   - Even in R&D mode, non-mock engines in `RESTRICTED`, `UNKNOWN`, or `REJECTED` status fail closed with `SpeechLicenseBlockedError`.

---

## 3. Fail-Closed Error Hierarchy

| Exception Class | Semantic Meaning | Retryable |
| :--- | :--- | :--- |
| `SpeechValidationError` | Invalid audio framing, sample rate, encoding, or size bound | No |
| `SpeechUnauthorizedError` | Missing auth, non-admin attempt at privileged op, cross-tenant access | No |
| `SpeechConsentError` | Missing, mismatched, or revoked speaker consent record | No |
| `SpeechLicenseBlockedError` | Missing/restricted model/dependency licensing status | No |
| `SpeechMockProhibitedError` | Mock provider attempted without explicit test permission | No |
| `SpeechSessionOwnershipError` | Stale `fencing_generation`, missing session, or invalid FSM transition | No |
| `SpeechBackpressureError` | Queue full or global/tenant concurrency cap reached (`429`/`503`) | Conditional (caller policy) |
| `SpeechTimeoutError` | Explicit STT/TTS deadline exceeded (`stt_timeout_ms`/`tts_timeout_ms`) | Conditional |
| `SpeechProviderFailureError` | Upstream/local provider error; no silent fallback allowed | No automatic silent switch |

---

## 4. Compatibility Path to Existing LiveKit / Speech Infrastructure

Future adapters bridging existing Phase 3B engines (`DeepgramSTT`, `CartesiaTTS`, `ElevenLabsTTS` in `poc/voice-agent/src/speech/`) onto `StreamingSTTEngine` / `StreamingTTSEngine` wrap [`AudioConverter`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/audio_converter.py) for `8 kHz mu-law <-> PCM16` and `16/24/48 kHz` resampling without modifying existing Phase 3B classes.

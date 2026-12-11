# Nexus Agent Platform — Phase 3C.1: Performance Qualification & Test Plan

**Date:** `2026-11-27`  
**Important Accuracy Statement (§5 & §12):** All latency, RTF, cancellation, and concurrency numbers in Section 1 are **proposed acceptance targets**, NOT achieved runtime measurements. In Phase 3C.1, ONLY isolated unit tests using synthetic PCM16 sine waves and explicitly marked `is_mock=True` engines were executed (`10 passed in 0.29s`).

---

## 1. Proposed Real-Time Acceptance Targets (§5)

| Metric | Target Threshold (Proposed Gate) | Statistical Reporting Required |
| :--- | :--- | :--- |
| **Warm TTS First-Audio Latency (TTFA)** | `p95 <= 400 ms` (short utterances `10–30 words`) | Report `p50`, `p95`, `p99`, sample count (`N >= 30`) |
| **Speech Generation Real-Time Factor (RTF)** | `< 0.5` (`generation_time / audio_duration`) | Report `p50`, `p95`, `p99` |
| **Barge-In Cancellation Latency** | `p95 < 250 ms` (trigger -> active stream stop & queue flush) | Report `p50`, `p95`, `p99` |
| **Initial Concurrency Floor** | `>= 2` simultaneous sessions with zero `429`/timeout errors | Record per-session & aggregate latency degradation |
| **Queue & Memory Stability** | Zero unbounded queues, zero monotonic RSS/VRAM leak over 20+ turns | Track `queue_depth`, process RSS, GPU/unified memory |
| **Tenant/Session Isolation** | `0` cross-session audio frames or transcript leakage events | Automated fault-injection verification |
| **Silent Fallback Rate** | `0` silent failovers to mock or unrequested provider | Verified fail-closed errors on missing/failing engines |

---

## 2. Phase 3C.1 Executed Automated Verification Results (Observed)

Executed via:
`poc/voice-agent/.venv/bin/pytest tests/test_phase3c1_voice_engine.py -v --tb=short`

| Test Function | Verified Invariant (§9) | Harness Type | Result |
| :--- | :--- | :--- | :--- |
| `test_audio_contract_and_sample_rate_encoding_validation` | `PCM_S16LE` rates/alignment, `MULAW` 8 kHz mono rule, `VoiceSessionContext` local-authority block | Synthetic PCM bytes | `PASSED` |
| `test_session_ownership_and_tenant_isolation` | External `ownership_validator` fencing on create/get & cross-tenant access denial | Synthetic frames + mock fencing map | `PASSED` |
| `test_cancellation_propagation_and_barge_in` | Parent -> child propagation, turn barge-in flush, `< 250 ms` mock loop cancellation | `ExplicitMockStreamingSTT`/`TTS` | `PASSED` |
| `test_bounded_queues_and_concurrency_backpressure` | Global/tenant session limits & `asyncio.Queue` maxsize backpressure (`SpeechBackpressureError`) | Synthetic frames | `PASSED` |
| `test_timeout_and_provider_failure_fail_closed` | `SpeechTimeoutError` on stalled TTS, `SpeechProviderFailureError` on upstream error chunk | `ExplicitMockStreamingTTS` | `PASSED` |
| `test_no_silent_mock_fallback_and_commercial_gate` | `allow_explicit_test_mock=False` blocks mocks; unknown engine fails closed; commercial config blocks mocks | Unit contract check | `PASSED` |
| `test_credential_and_transcript_pii_redaction` | Email/SSN, Bearer secret, API key, DSN, and raw `bytes` audio redaction | Synthetic strings + bytes | `PASSED` |
| `test_voice_consent_enforcement_and_revocation` | Consent requirement, cross-tenant consent block, instant revocation blocking synthesis | In-memory `VoiceConsentRegistry` | `PASSED` |
| `test_metrics_percentiles_and_turn_pipeline` | Full STT -> LLM -> TTS synthetic pipeline & exact `p50`/`p95`/`max` calculation | `ExplicitMockStreamingSTT`/`TTS` | `PASSED` |
| `test_voicestudio_isolation_adapter_boundaries` | Disabled-by-default, loopback block, license block, live-call block, non-admin clone block, Bearer-only headers | Mocked async transport | `PASSED` |

**Total:** `10 passed in 0.29s` (`pytest 9.2.0`, Python `3.14.6`). Mock test timings do NOT reflect real speech model inference latency.

---

## 3. Future Real-Model Qualification Execution Matrix (Phase 3C.2+, Pending Approval)

Once a candidate commercial-reviewable engine and sandbox host are approved:
1. Run `N >= 30` short (`10–30w`), medium (`50–100w`), and long (`200–500w`) turns using `VoiceObservabilityCollector` across `1`, `2`, `5`, and `10` concurrent sessions.
2. Execute mid-utterance barge-in injection at `t = 400 ms` across 20 runs and compute `p50`, `p95`, `p99` `cancellation_latency_ms`.
3. Enforce fail-closed abort if any engine hits OOM, silent fallback, cross-session bleed, or fails `p95 TTFA <= 400 ms` / `RTF < 0.5` / `p95 cancel < 250 ms`.

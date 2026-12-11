# Nexus Agent Platform — Phase 3C.2: Automated Test Results

**Execution Date:** `2026-11-27`  
**Python Environment:** `poc/voice-agent/.venv/bin/python` (`Python 3.14.6`, `pytest 9.2.0`, `pydantic 2.14.4`, `psycopg 3.3.9`)  
**PostgreSQL Instance:** Local PostgreSQL `16.16` (`127.0.0.1:5433`, DB `nexus_telephony`, unprivileged runtime role `nexus_app`)

---

## 1. Executed Command & Verbatim Summary

**Command:**
```bash
poc/voice-agent/.venv/bin/pytest \
  tests/test_phase3c1_voice_engine.py \
  tests/test_phase3c2_voice_engine_adapters.py \
  tests/test_phase3c2_postgres_persistence.py \
  tests/test_fallback_safety.py \
  -v --tb=short
```

**Observed Output Summary:** `23 passed in 1.02s` (`0 failed`, `0 skipped`, `0 errors`).

---

## 2. Test Suite Breakdown & Mock/Live Attribution

| Suite / Case | Type | Transport / DB Used | Outcome |
| :--- | :--- | :--- | :--- |
| `tests/test_phase3c1_voice_engine.py` (10 tests) | Unit | Synthetic PCM16 + `ExplicitMockStreamingSTT`/`TTS` + mock VS transport | `10 PASSED` |
| `test_deepgram_streaming_stt_headers_redaction_and_cancel` | Unit (Mocked WSS) | `FakeWebSocketConnection` + synthetic PCM16 | `PASSED` |
| `test_deepgram_cancel_blocks_stale_callbacks_and_missing_creds` | Unit (Mocked WSS) | `FakeWebSocketConnection` | `PASSED` |
| `test_cartesia_incremental_streaming_ttfa_rtf_and_cancel` | Unit (Mocked WSS) | `FakeWebSocketConnection` + synthetic PCM16 | `PASSED` |
| `test_cartesia_timeout_and_error_fail_closed` | Unit (Mocked WSS) | Stalled `FakeWebSocketConnection` | `PASSED` |
| `test_elevenlabs_explicit_pcm_negotiation_and_cancel_closes_socket` | Unit (Mocked WSS) | `FakeWebSocketConnection` + synthetic PCM16 | `PASSED` |
| `test_provider_registry_no_silent_fallback_or_default_mock` | Unit | In-memory `SpeechEngineRegistry` | `PASSED` |
| `test_audio_streaming_pipeline_fencing_resampling_barge_in_and_timeouts` | Unit (Mocked LiveKit AudioSource + Real `MediaEgressGate`) | Synthetic `MULAW`/PCM16 + `FakeLiveKitAudioSource` | `PASSED` |
| `test_prometheus_exporter_bounded_labels_and_idempotence` | Unit | `VoiceEngineMetricsExporter` + `GLOBAL_METRICS` | `PASSED` |
| `test_real_provider_benchmark_runner_refuses_without_opt_in` | Unit | `run_tts_qualification_benchmark` | `PASSED` |
| `test_postgres_voice_consent_rls_durability_and_revocation` | **Integration (Real PostgreSQL 16.16)** | `apply_voice_engine_migrations` + `nexus_app` `FORCE ROW LEVEL SECURITY` | `PASSED` |
| `test_postgres_session_ownership_validator_fencing` | **Integration (Real PostgreSQL 16.16)** | `telephony_stream_reservations` + `PostgresSessionOwnershipValidator` (+ `BrokenRepo` DB outage injection) | `PASSED` |
| `tests/test_fallback_safety.py` (2 tests) | Regression Unit | Existing Nexus ModelManager fallback safety tests | `2 PASSED` |

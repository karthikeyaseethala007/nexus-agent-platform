# Nexus Agent Platform — Phase 3B.2.9 Test Report

**Environment Observed:**
- OS / Arch: macOS (`darwin`), local host (Docker not installed; local LiveKit binary + local PostgreSQL on `127.0.0.1:5433` test DB `nexus_phase3b2_test`)
- Python: `3.14.6` (`poc/voice-agent/.venv/bin/python`)
- Pytest: `9.2.0` (`poc/voice-agent/.venv/bin/pytest`)
- LiveKit Server binary: `livekit-server version 1.13.11` (`poc/voice-agent/bin/livekit-server`)
- Twilio Python SDK (`twilio`): Not installed in `.venv` (`TwilioRequestValidator` used)

---

## 1. Verification Matrix (Clean Standalone Runs)

| Suite / Check | Exact Command | Passed | Failed | Skipped / Blocked | Notes |
|---|---|---:|---:|---:|---|
| Bytecode compilation | `poc/voice-agent/.venv/bin/python -m compileall -q poc/voice-agent/src poc/voice-agent/tests tests` | OK | 0 | 0 | Clean exit `0` (`COMPILEALL_OK`) |
| **Phase 3B.2.9 Hardening** | `poc/voice-agent/.venv/bin/pytest -v -s tests/test_phase3b29_carrier_edge_hardening.py` | **5** | 0 | 0 | Passed in `4.49s`. Covers F1 race reproduction + barriers + timeout/error/cancel, Twilio & Exotel **simulator** auth state machines, and F4 legacy WS gating |
| **Phase 3B.2.8 Hard Boundaries (Real LiveKit SFU + PG)** | `NEXUS_3B28_SFU_LOG=.../phase-3b-2-9-3b28-sfu.log NEXUS_3B28_METRICS_JSON=.../phase-3b-2-9-3b28-metrics.json poc/voice-agent/.venv/bin/pytest -v -s tests/test_phase3b28_hard_media_boundaries.py` | **5** | 0 | 0 | Passed in `11.08s`. Updated Twilio/Exotel simulators pass with authentic `X-Twilio-Signature` and `< 256`-char `start` capabilities |
| **Voice Agent Unit Suites** | `poc/voice-agent/.venv/bin/pytest -q poc/voice-agent/tests/ --ignore=poc/voice-agent/tests/test_live_sfu_integration.py` | **128** | 0 | 1 ignored file | Passed in `9.07s`. (`test_live_sfu_integration.py` requires externally started `127.0.0.1:7880`/`8080` daemons; SFU integration is exercised instead by self-spawning suites in `tests/`) |
| **Targeted Telephony & Persistence** | `poc/voice-agent/.venv/bin/pytest -v poc/voice-agent/tests/test_twilio_media_stream_handler.py poc/voice-agent/tests/test_exotel_voice_stream.py poc/voice-agent/tests/test_twilio_validator.py poc/voice-agent/tests/test_telephony_persistence.py` | **10** | 0 | 0 | Passed in `0.37s` |
| **Full Root Test Suite** | `NEXUS_3B27_SFU_LOG=.../phase-3b-2-9-3b27-sfu.log ... poc/voice-agent/.venv/bin/pytest -q tests/` | **182** | **8** | 0 | `64.17s`. All 8 failures are pre-3B.2.9 tests opening `/ws/streams/twilio/{call_sid}` or `/ws/streams/exotel/{call_sid}` without `enable_legacy_worker_ws=True` (expected Finding 4 enforcement) |
| **Legacy DB Non-Touch Check** | Python `psycopg` query on `nexus_telephony` (`127.0.0.1:5433`) | Verified | 0 | 0 | `model_tenant_keys=2`, `model_tenant_credentials=2` unchanged |
| **Phase 3B.2.8 ZIP Integrity Check** | `shasum -a 256 nexus-phase-3b-2-8-remediation-bundle.zip nexus-phase-3b-2-8-manifest.txt` | Verified | 0 | 0 | `nexus-phase-3b-2-8-remediation-bundle.zip` = `6896748542ad178688b1807b6a5d177f28232884a3206c3105c3ce1fbcfba200` (unchanged) |

---

## 2. Analysis of the 8 Expected Failures in `tests/` (Finding 4 Impact)

All 8 failures in `poc/voice-agent/.venv/bin/pytest -q tests/` occur exclusively because legacy direct worker WebSocket endpoints (`/ws/streams/twilio/{call_sid}` and `/ws/streams/exotel/{call_sid}`) are intentionally unmounted by default and in `strict_mode=True`:
1. `tests/test_p04_telephony_webhooks_and_sessions.py::test_asgi_twilio_and_exotel_webhooks_and_websocket_cleanup`
2. `tests/test_phase3b22_remediation.py::test_h1_durable_one_time_stream_token_concurrent_rejection_header_auth_and_redaction`
3. `tests/test_phase3b23_remediation.py::test_p01_ws_concurrent_tokens_and_consumed_token_non_reusability`
4. `tests/test_phase3b23_remediation.py::test_p02_websocket_factory_accept_and_active_cancellation_cleanup`
5. `tests/test_phase3b23_remediation.py::test_p03_agent_config_validation_and_end_to_end_model_manager_propagation`
6. `tests/test_phase3b24_lease_loss_remediation.py::test_g_transient_renewal_error_permanent_termination_and_new_session_owner`
7. `tests/test_phase3b26_live_sfu_and_distributed_fencing.py::test_server_ws_bootstrap_generation_validator_end_to_end`
8. `tests/test_phase3b27_sfu_eviction_fencing.py::test_sfu_evict_02_concurrent_publish_race_and_server_ws_takeover`

Note: Every other test in those files (including real LiveKit SFU eviction/admission tests in `test_phase3b26`, `test_phase3b27`, and `test_phase3b28`) passed (`182/182` non-legacy-WS tests passed).

---

## 3. Observed Real SFU & Carrier Edge Benchmark Metrics (`phase_3b_2_9`)

- From [phase-3b-2-9-3b28-metrics.json](file:///Users/karthikeya.s/.gemini/antigravity/brain/466315c7-28d4-478b-a18e-b1e8bbd86067/phase_3b_2_9/phase-3b-2-9-3b28-metrics.json) (10 concurrent sessions, 100 audio frames benchmarked):
  - `edge_transport_rtt_ms_p50`: `2.693 ms`, `p95`: `7.781 ms`, `max`: `11.256 ms`
  - `egress_revocation_ms_p50`: `1.489 ms`, `max`: `1.998 ms`
  - `full_7state_takeover_ms_p50`: `159.334 ms`, `max`: `189.632 ms`
  - `max_rss_mb`: `444.86 MB`
- From [phase-3b-2-9-3b27-metrics.json](file:///Users/karthikeya.s/.gemini/antigravity/brain/466315c7-28d4-478b-a18e-b1e8bbd86067/phase_3b_2_9/phase-3b-2-9-3b27-metrics.json):
  - `eviction_duration_ms`: `8.637 ms`
  - `stale_pub_outcomes`: `late_audio_rejected=true`, `late_data_rejected=true`, `reconnect_blocked=true`

**Important Labeling:** All Twilio and Exotel WebSocket tests in this report were executed against **local FastAPI/Starlette WebSocket simulators**. Neither live Twilio nor live Exotel telephony calls were placed or verified.

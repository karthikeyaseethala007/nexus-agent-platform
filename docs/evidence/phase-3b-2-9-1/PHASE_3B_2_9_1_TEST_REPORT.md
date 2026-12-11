# Nexus Agent Platform — Phase 3B.2.9.1 Test Report

**Environment Observed:**
- OS: macOS (`darwin`), local host (Docker not installed; local PostgreSQL 5433 isolated test DB `nexus_phase3b2_test`, local `livekit-server` binary `1.13.11`)
- Python: `3.14.6` (`poc/voice-agent/.venv/bin/python`)
- Pytest: `9.2.0` (`poc/voice-agent/.venv/bin/pytest`)

---

## 1. Test Execution Summary (All Checks Run After Final Edit)

| Suite / Check | Exact Command | Passed | Failed | Skipped / Blocked | Notes |
|---|---|---:|---:|---:|---|
| Bytecode compilation | `poc/voice-agent/.venv/bin/python -m compileall -q poc/voice-agent/src poc/voice-agent/tests tests` | OK | 0 | 0 | Clean exit `0` (`COMPILEALL_OK`) |
| **Full Root `tests/` Suite** (includes `3B.2.9.1`, `3B.2.9`, `3B.2.8` real SFU, `3B.2.7` real SFU, `3B.2.6` real SFU, `3B.2.1–3B.2.5`, `P0.1–P0.5`, & all 8 migrated legacy tests) | `NEXUS_3B27_SFU_LOG="$PWD/docs/evidence/phase-3b-2-9-1/phase-3b-2-9-1-3b27-sfu.log" NEXUS_3B27_METRICS_JSON="$PWD/docs/evidence/phase-3b-2-9-1/phase-3b-2-9-1-3b27-metrics.json" NEXUS_3B28_SFU_LOG="$PWD/docs/evidence/phase-3b-2-9-1/phase-3b-2-9-1-3b28-sfu.log" NEXUS_3B28_METRICS_JSON="$PWD/docs/evidence/phase-3b-2-9-1/phase-3b-2-9-1-3b28-metrics.json" poc/voice-agent/.venv/bin/pytest -q tests/` | **194** | **0** | 0 | Passed in `66.34s` (2 Pydantic/VAD RuntimeWarnings pre-existing in `test_p02`) |
| **Voice-Agent Suite** (`test_twilio_adapter`, `test_exotel_adapter`, stream handlers, validator, persistence, security, codecs, etc.) | `poc/voice-agent/.venv/bin/pytest -q poc/voice-agent/tests/ --ignore=poc/voice-agent/tests/test_live_sfu_integration.py` | **128** | **0** | 1 external-daemon test file ignored | Passed in `9.05s`. `poc/voice-agent/tests/test_live_sfu_integration.py` requires pre-running local `127.0.0.1:7880`/`8080` daemons; self-spawning real SFU tests ran in `tests/` |
| Legacy DB Check (`nexus_telephony`) | `psycopg` query on `model_tenant_keys` & `model_tenant_credentials` | Verified | 0 | 0 | `model_tenant_keys=2`, `model_tenant_credentials=2` untouched |
| Prior Bundle Preservation | `shasum -a 256 nexus-phase-3b-2-8-remediation-bundle.zip nexus-phase-3b-2-9-remediation-bundle.zip` | Verified | 0 | 0 | 3B.2.8 ZIP (`6896748...`) and 3B.2.9 ZIP (`100b3d6...`) byte-identical |
| Secret / PII Log Scan | `grep -rnE ... docs/evidence/phase-3b-2-9-1/` | Clean | 0 | 0 | `NO_LOG_SECRETS_FOUND` |

---

## 2. Phase 3B.2.9.1 Focused Suite Breakdown (`tests/test_phase3b29_1_inbound_edge_integration.py`)

1. `test_3b291_twilio_inbound_webhook_to_edge_complete_flow_simulator` (**PASSED** — `[SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]`):
   - Verified untrusted `X-Forwarded-Host` `403`, missing `CallSid` `400`, XML attribute escaping (`&`, `"`, `'`, `<`, `>`), zero query-string capability in TwiML `<Stream url>`, `<Parameter name="nexus_cap">`, PII exclusion (`From`/`To` absent from TwiML), unmounted legacy `/ws/streams/...` routes, real loopback trusted-proxy WebSocket handshake (`wss://edge.nexus.example/edge/v1/carrier/twilio/{call_sid}` + `X-Twilio-Signature`), pre-start media rejection, capability consumption, mu-law inbound media admission, cross-restart replay failure, and zero log leaks.
2. `test_3b291_exotel_inbound_fail_closed_and_edge_simulator_limitations` (**PASSED** — `[SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]`):
   - Verified `ExotelAdapter` rejects `nexus_cap`/query-string tokens cleanly without inventing fields, `/webhooks/exotel/voice` fails closed (`501 ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED`) with zero dangling DB state, and `CarrierMediaEdge` `/edge/v1/carrier/exotel/{call_sid}` still enforces queryless `connected -> start.custom_parameters.nexus_cap` in simulator mode.
3. `test_3b291_cross_carrier_tenant_call_generation_and_revoked_isolation` (**PASSED**):
   - Verified cross-carrier (Twilio cap vs Exotel, Exotel cap vs Twilio), cross-call, cross-tenant, generation `N` vs `N+1` takeover invalidation, and live control-plane session revocation blocking re-admission.
4. `test_3b291_duplicate_webhook_retry_failure_timeout_and_reservation_loss` (**PASSED**):
   - Verified duplicate webhook replay rejection (`403`), active conflict webhook retry blocking (`409`, single authorization row), mid-flight capability persistence failure rollback, bounded capability timeout revocation (`504 ERR_CAPABILITY_PROVISION_TIMEOUT`, `revoked_at IS NOT NULL`), TwiML build failure rollback, and reservation loss blocking admission.

---

## 3. Observed Real SFU Metrics (Captured During Root Suite `194 passed`)

- [phase-3b-2-9-1-3b27-metrics.json](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3b-2-9-1/phase-3b-2-9-1-3b27-metrics.json): `eviction_duration_ms = 7.246 ms`, `late_audio_rejected = true`, `late_data_rejected = true`, `reconnect_blocked = true`.
- [phase-3b-2-9-1-3b28-metrics.json](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3b-2-9-1/phase-3b-2-9-1-3b28-metrics.json): 10 concurrent sessions / 100 frames, `edge_transport_rtt_ms_p50 = 2.706 ms` (`max = 15.061 ms`), `egress_revocation_ms_p50 = 1.691 ms` (`max = 1.901 ms`), `full_7state_takeover_ms_p50 = 160.462 ms` (`max = 182.908 ms`).

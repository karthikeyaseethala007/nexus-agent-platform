# Nexus Agent Platform — Phase 3C.3: Multi-Session & Isolation Report

**Date:** `2026-11-27`  
**Verification Suites:** `test_two_concurrent_sessions_isolation_faults_and_restart_metrics`, `test_worker_postgres_lease_loss_and_consent_enforcement`, `test_agent_isolation_wait_state_cancellation_and_provider_disconnect`.

---

## 1. Verified Isolation & Fault-Injection Matrix (§5)

| Scenario | Evidence Basis | Verification Outcome |
| :--- | :--- | :--- |
| **1 Concurrent Session** | Verified in Cartesia & ElevenLabs worker E2E flows + Postgres test | `PASSED` |
| **2 Concurrent Sessions** | `tenant-A` (`sess-tA`) and `tenant-B` (`sess-tB`) running concurrently on shared `LiveKitVoiceEngineWorkerHost` | `PASSED` |
| **Tenant & Audio/Transcript Isolation** | Verified zero cross-session transcripts (`Beta` absent from `sA`, `Alpha` absent from `sB`) and strict `(tenant_id, session_id)` audio frame ownership | `PASSED` |
| **Agent Isolation (`resolve_authorized_agent_config`)** | `tenant-beta` requesting `agent-alpha-only` rejected fail-closed with `AgentConfigurationError` | `PASSED` |
| **Duplicate Sequence Rejection** | Reused input sequence rejected with `SpeechValidationError` | `PASSED` |
| **Stale Generation Rejection** | Session/frame/egress checks reject stale generation (`gen=1` after takeover to `gen=2`) with `SpeechSessionOwnershipError` | `PASSED` |
| **Queue Saturation** | Exceeding `max_queue_frames=4` raises `SpeechBackpressureError` immediately | `PASSED` |
| **Provider Disconnection** | `ConnectionResetError` on `ws.send_bytes` trapped in feeder loop, increments error telemetry without host crash | `PASSED` |
| **PostgreSQL Lease Loss** | Live PostgreSQL `telephony_stream_reservations` takeover revokes `worker-1`, triggers `MediaEgressGate` closure & `SpeechSessionOwnershipError` | `PASSED` (Real PostgreSQL 16.16) |
| **Worker Cancellation, Restart & Concurrent Teardown** | `host.restart()` & `host.shutdown_all()` drain active tasks cleanly (`active_sessions_count == 0`, hung close bounded by `shutdown_timeout_sec`) | `PASSED` |

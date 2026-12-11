# Nexus Agent Platform — Phase 3C.4A: Disconnect and Reconnect Report

**Date:** `2026-11-27`  
**Scenarios Covered:** Scenarios D & G (`test_3c4a_scenarios_de_two_sessions_isolation_and_reconnect`, `test_3c4a_scenarios_fg_postgres_fencing_consent_and_sfu_faults`, `test_3c4a_sfu_disconnect_faults_audio_integrity_and_percentiles`)

---

## 1. Verified Lifecycle Scenarios

- **Client Disconnect Mid-Stream:** Client `AudioSource.aclose()` + `c_room.disconnect()` handled gracefully while worker tears down without stalled tasks.
- **Worker Disconnect & Cleanup Timing:** `w_room.disconnect()` + `host.shutdown_all()` completed clean session teardown in **`7.64 ms`** (`cleanup_ms=7.64`).
- **SFU Room Deletion While Active:** Calling `LiveKitAPI.room.delete_room(...)` on a live room triggered WebRTC `disconnected` callback within timeout (`< 5 s`), followed by clean worker teardown (`active_sessions_count == 0`).
- **Worker Restart & Collector Idempotence:** `await host.restart()` cleanly cleared all active sessions (`active_sessions == 0`, `restart_count == 1`) while preserving the singleton `VoiceEngineMetricsExporter` (`# TYPE nexus_voice_tts_ttfa_seconds histogram` rendered exactly once).
- **Generation-Fenced Reconnection:** After advancing active generation to `2`, attempting to start/reconnect under stale `fencing_generation=1` failed closed with `SpeechSessionOwnershipError`, whereas `fencing_generation=2` succeeded with `publication_gate.is_open == True`.

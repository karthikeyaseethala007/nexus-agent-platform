# Nexus Agent Platform — Phase 3C.4A: Fault Injection Report

**Date:** `2026-11-27`

---

## 1. Fault Injection Matrix Across Real Local SFU & PostgreSQL (§6G)

| Fault Scenario | Where Executed | Observed System Behavior | Status |
| :--- | :--- | :--- | :--- |
| **Uncreated Room Join (`auto_create: false`)** | `test_3c4a_scenarios_ab_real_sfu_webrtc_audio_and_integrity` | LiveKit SFU rejects join with `404 Not Found - requested room does not exist` | `PASSED` |
| **Room Deletion While Worker Active** | `test_3c4a_scenarios_fg_postgres_fencing_consent_and_sfu_faults` | `LiveKitAPI.room.delete_room` fires WebRTC `disconnected` event; host tears down cleanly | `PASSED` |
| **SFU Disconnect During Inbound/Outbound Audio** | `test_3c4a_sfu_disconnect_faults_audio_integrity_and_percentiles` | `c_room.disconnect()` + `w_room.disconnect()` complete shutdown cleanly (`7.64 ms`, `0` hung tasks) | `PASSED` |
| **Audio Queue Saturation** | `test_3c4a_sfu_disconnect_faults_audio_integrity_and_percentiles` | Exceeding `max_input_queue_frames=2` raises `SpeechBackpressureError` immediately | `PASSED` |
| **Delayed Adapter Response & LLM Wait Cancel** | `test_3c4a_sfu_disconnect_faults_audio_integrity_and_percentiles` | `trigger_barge_in` interrupts `delay_sec=0.05` LLM wait cleanly (`< 250 ms`) | `PASSED` |
| **Stale Generation & Lease Takeover** | `test_3c4a_scenarios_de...` & `..._fg...` | PostgreSQL reservation bump / gen=1 vs gen=2 fails closed at `MediaEgressGate` & `VoiceSessionManager` | `PASSED` |
| **Duplicate Sequence Number** | `test_3c4a_sfu_disconnect_faults_audio_integrity_and_percentiles` | Duplicate `sequence=0` raises `SpeechValidationError` fail-closed | `PASSED` |
| **Hung Adapter / Source Teardown** | `test_phase3c3_livekit_worker_e2e.py` (included in §10 sweep) | Shutdown finishes within `< 1.0 s` bounded timeout (`cleanup_errors` populated) | `PASSED` |

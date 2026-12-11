# Nexus Agent Platform — Phase 3C.4A: WebRTC Audio Transport Report

**Date:** `2026-11-27`  
**Scenario Covered:** Scenario A (`test_3c4a_scenarios_ab_real_sfu_webrtc_audio_and_integrity`)

---

## 1. Real WebRTC Media Transport Evidence

| Transport Direction | Real SDK Objects | Observed Frame Geometry & Count |
| :--- | :--- | :--- |
| **Inbound (Client -> SFU -> Worker)** | Client `rtc.AudioSource(16000, 1)` -> `LocalAudioTrack` -> `livekit-server` -> Worker `rtc.AudioStream(track, 16000, 1, frame_size_ms=20)` -> `worker_session.push_inbound_audio` | `in_frames=26` (`sample_rate=16000 Hz`, `num_channels=1`, `640` bytes = `20 ms` `PCM_S16LE`), forwarded live into `DeepgramStreamingSTT` (`dg_ws.sent_bytes >= 10`) |
| **Outbound (Worker -> SFU -> Client)** | `CartesiaStreamingTTS` -> `MediaEgressGate` -> Worker `rtc.AudioSource(24000, 1)` -> `livekit-server` -> Client `rtc.AudioStream(track, 24000, 1, frame_size_ms=20)` | `out_frames_nonsilent=9` (`sample_rate=24000 Hz`, `num_channels=1`, `960` bytes = `20 ms` `PCM_S16LE`), decoded RMS > `500.0`, monotonic client timestamps |

- **Connection Timings:** `worker_conn_ms = 11.67 ms`, `client_conn_ms = 14.74–16.22 ms`.
- **End-to-End Turn Delivery Across SFU:** `turn_to_client_audio_ms = 74.56 ms` from STT `end_of_turn` event through `ModelManager` -> mocked TTS -> `MediaEgressGate` -> real WebRTC Opus encode/SFU/decode on the client.

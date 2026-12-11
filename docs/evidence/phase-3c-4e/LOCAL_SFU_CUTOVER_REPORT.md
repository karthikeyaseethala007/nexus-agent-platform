# Phase 3C.4E: Real Local SFU Cutover Report

**Date:** `2026-11-28`  
**SFU Runtime:** Ephemeral loopback `livekit-server v1.13.11` (`127.0.0.1`, `room.auto_create=false`)  
**Scope:** Local WebRTC media path with scripted/injected STT & TTS WebSocket frames (not real cloud providers or PSTN).

---

## 1. Client-Observed Stale Frame & Latency Measurements (`test_06_client_observed_sfu_cutover_regression_repeated`)

Across 3 back-to-back live WebRTC room cutover trials (`440 Hz` old utterance -> `trigger_barge_in` -> `1320 Hz` new utterance):

| Trial | Worker Barge-In Latency (`total_barge_in_ms`) | Client-Observed Cutover Latency (`first_new_ns - t_barge_ns`) | Stale `450 Hz` Frames After `first_new_ns` (`old_after_new`) |
| :---: | :---: | :---: | :---: |
| Trial 1 | `0.219 ms` | `49.48 ms` | `0` (`[]`) |
| Trial 2 | `0.185 ms` | `49.29 ms` | `0` (`[]`) |
| Trial 3 | `0.206 ms` | `47.78 ms` | `0` (`[]`) |

Additionally verified **8 consecutive full runs** (`8/8` passes, `0` failures) of [test_phase3c4a_local_sfu_qualification.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4a_local_sfu_qualification.py), including `test_3c4a_scenario_c_client_observed_barge_in`.

---

## 2. Residual Client-Side Receive Buffer Limitation

- Clearing `rtc.AudioSource.clear_queue()` stops queued worker frames cleanly and prevents post-barge-in audio submission from the worker.
- Frames already transmitted out of the worker's WebRTC publisher before `clear_queue()` and buffered inside SFU forwarding pipelines or the remote subscriber's `rtc.AudioStream` jitter/Opus decode buffer (~1–2 frames / 20–40ms) **cannot be retracted retroactively** over RTP. Client-observed clean cutover relies on worker-side epoch fencing + immediate queue flush completing before Turn 2 audio enters the track.
- **Note:** All measurements here reflect local loopback WebRTC + scripted/injected adapter timing; they must NOT be cited as real cloud provider latency or production capacity performance.

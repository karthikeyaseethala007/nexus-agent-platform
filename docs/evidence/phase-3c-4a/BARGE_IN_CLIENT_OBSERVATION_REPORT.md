# Nexus Agent Platform — Phase 3C.4A: Client-Observed Barge-In Report

**Date:** `2026-11-27`  
**Scenario Covered:** Scenario C (`test_3c4a_scenario_c_client_observed_barge_in`)  
**Accuracy Boundary (§6C):** These measurements characterize local WebRTC SFU propagation and injected mock adapter cancellation — **not** end-to-end cloud provider or PSTN carrier cancellation latency.

---

## 1. Multi-Layer & Client-Observed Measurements

Old utterance (`440 Hz` sine wave, `60 x 20 ms` frames) streamed over real `rtc.AudioSource` -> local `livekit-server` -> WebRTC Client. Once client confirmed `440 Hz` frames arriving, controlled barge-in fired (`trigger_barge_in`) and switched to `1320 Hz` new utterance (`20 x 20 ms` frames):

| Layer / Observation Point | Observed Value | Interpretation |
| :--- | :--- | :--- |
| **1. `AudioSource.clear_queue()`** (`src_flush_ms`) | `0.023 ms` | Native WebRTC FFI source buffer clear |
| **2. `AudioStreamingPipeline.flush_on_barge_in()`** (`pipe_flush_ms`) | `0.001 ms` | Queue drain + old `utterance_id` blacklist |
| **3. `CartesiaStreamingTTS` Cancel Dispatch** (`adapter_cancel_ms`) | `0.138 ms` | Sent `{"context_id": ..., "cancel": true}` on injected WS |
| **Total Worker-Side Barge-In** (`total_worker_barge_ms`) | **`0.163 ms`** | Complete worker-local teardown before Turn 2 |
| **Last Old (`~440 Hz`) Frame Observed on Client** (`last_old_rel_barge_ms`) | **`28.97 ms`** after barge-in trigger | In-flight SFU/Opus jitter packet already decoded |
| **First New (`~1320 Hz`) Frame Observed on Client** (`client_first_new_after_barge_ms`) | **`48.16 ms`** after barge-in trigger | Client receives Turn 2 cleanly over SFU |
| **Old-Utterance Leakage After New Utterance Starts** | **`0` frames** | `old_after_new == []` strictly verified |

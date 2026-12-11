# Phase 3C.4E: Barge-In Race Root-Cause Analysis

**Date:** `2026-11-28`

---

## 1. Deterministic Reproduction Findings (`SFU FULL RUN 5`)

Reproduced `test_3c4a_scenario_c_client_observed_barge_in` failure (`old_after_new = [(156087327985083, 450.0), (156087348021250, 450.0)]`) with `--showlocals`. Two distinct issues existed across the worker boundary and test observation logic:

### Root Cause 1: Unfenced Worker Publication Critical Section & Queue Clear Ordering
1. Previously in [livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py):
   - `trigger_barge_in()` executed `self.audio_source.clear_queue()` **before** cancelling `turn_cancel` and awaiting `_active_turn_task`.
   - Between `_execute_voice_turn`'s frame check (`line 593`) and actual FFI buffer submission inside `audio_source.capture_frame(lk_frame)`, execution yielded across multiple `await` points:
     1. `await self.bridge.publish_output_frame(out_frame)`
     2. `async with self.publication_gate._admission_lock:`
     3. `await op_task` (`MediaEgressGate._execute_admitted_op`)
     4. `async with self.publication_gate._dispatch_lock:`
     5. `await self.audio_source.capture_frame(lk_frame)`
   - Because `LiveKitVoiceEngineBridge.publish_output_frame` had **no per-utterance monotonic generation fence**, any in-flight old-utterance frame suspended at `MediaEgressGate` locks could resume **after** the initial `clear_queue()` (or even after a newer turn started) and push stale audio into `audio_source`.
   - Nor did `trigger_barge_in()` serialize concurrent callers via a dedicated lock or issue a guarded post-drain `audio_source.clear_queue()`.

### Root Cause 2: Pre-Barge-In Opus Onset Transient False-Match in Scenario C
Observed directly in `SFU FULL RUN 5` (`client_events` vs `t_barge_ns = 156087334400416`):
- Frame 1 of Turn 1 (`440 Hz` old utterance) arrived at `156087307969958` (**`26.4 ms` BEFORE `t_barge_ns`**) with Opus cold-start transient `rms=2472.6, est_freq=1075.0 Hz`.
- Scenario C (`line 612`) scanned `client_events` **without** filtering `ns >= t_barge_ns`, falsely matching Frame 1 (`-26.4ms` pre-barge-in!) as `first_new_ns`.
- Actual Turn 1 `450.0 Hz` frames continued at `t_barge_ns - 6.4ms` and `t_barge_ns + 13.6ms`, whereas Turn 2 (`1350.0 Hz` / `1300.0 Hz`) arrived cleanly at **`t_barge_ns + 35.6ms`** with **zero** old `450 Hz` frames afterward.

---

## 2. Queue Layers vs Client Receive Buffer Boundaries

- **Layer 1 — Worker Pipeline Queue (`AudioStreamingPipeline.output_queue`):** Deterministically cleared and utterance-blacklisted via `flush_on_barge_in()`.
- **Layer 2 — LiveKit `rtc.AudioSource` Hardware Buffer:** Cleared immediately via `clear_queue()` (unblocking suspended `capture_frame`) AND cleared again strictly post-drain *only if* `current_epoch == fenced_epoch`, with `LiveKitVoiceEngineBridge` fencing stale epochs inside `_dispatch_lock`.
- **Layer 3 — Client WebRTC Jitter / SFU Buffers (`rtc.AudioStream`):** Once a packet has left `rtc.AudioSource` over RTP through the SFU to a remote client before barge-in triggers (`~13.6 ms` tail in Run 5), `audio_source.clear_queue()` **cannot retroactively un-send delivered network frames**. Cutover isolation requires clearing worker/source audio cleanly *before* Turn 2 begins publishing.

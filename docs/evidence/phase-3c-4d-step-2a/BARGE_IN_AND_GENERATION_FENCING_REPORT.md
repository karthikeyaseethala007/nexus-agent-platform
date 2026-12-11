# Phase 3C.4D Step 2A: Barge-In & Generation Fencing Preservation Report

**Date:** `2026-11-28`

---

## 1. Preserved Phase 3C.4E Barge-In Mechanics

- Frozen file [livekit_bridge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_bridge.py) (`9efea583754a2a0275d606fc280105bf7f9842cdb1e092ec7534ed3424fb1fd2`), frozen test [test_phase3c4e_barge_in_race.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4e_barge_in_race.py) (`9af0df5de4c44cbd3c8df4fc88e5d41639be2e8581101c335e28411457188af6`), and frozen test [test_phase3c4a_local_sfu_qualification.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4a_local_sfu_qualification.py) (`3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4`) are **100% unmodified**.
- Every incremental audio frame emitted from streaming clauses passes through `_publish_tts_chunk` checking:
  1. `turn_cancel.is_cancelled`
  2. `out_frame.utterance_id != utterance_id`
  3. `self.bridge.is_utterance_current(utterance_id, utterance_epoch)`
  4. `MediaEgressGate.execute("audio_capture", ...)` (`LiveKitVoiceEngineBridge.publish_output_frame`)
- `trigger_barge_in()` retains exact 3-layer atomic fencing (`invalidate_utterance`, `pipeline.flush_on_barge_in`, initial `clear_queue`, bounded turn task drain, and epoch-guarded Layer-3 clear so old turns can never wipe newer turns' audio).
- Verified under overlapping/repeated barge-ins (`br.total_barge_in_ms < 500ms`) and real local WebRTC SFU 450Hz -> 1000Hz cutover (`old_after_new == []`).

# Nexus Agent Platform — Phase 3C.3: Barge-In & Cancellation Report

**Date:** `2026-11-27`  
**Source:** [`livekit_worker_integration.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py) (`trigger_barge_in`)

---

## 1. Per-Layer Cancellation Behavior & Observed Mock Probe Timings (§4)

Triggered via either caller speech (`_consume_stt_results` detecting active turn + non-empty speech) or explicit `await sess.trigger_barge_in(...)`, producing `BargeInLatencyBreakdown`:

| Layer | Action Performed | Observed In-Memory Probe Latency |
| :--- | :--- | :--- |
| **1. `LiveKit AudioSource`** | `self.audio_source.clear_queue()` flushes queued outbound WebRTC playback frames | `0.005 ms` (mocked sink) |
| **2. `AudioStreamingPipeline`** | `flush_on_barge_in()` drains `output_queue` AND blacklists old `utterance_id` (`_cancelled_utterance_ids`) | `0.004 ms` |
| **3. Provider Adapter & Turn Task** | `turn_cancel.cancel(...)` sends Cartesia JSON `{"context_id": ..., "cancel": true}` (or ElevenLabs WebSocket close), awaits `_active_turn_task` within `shutdown_timeout_sec` | `0.132 ms` (mocked WSS) |
| **Total Barge-In Propagation** | All 3 layers flushed & fenced end-to-end (`total_barge_in_ms`) | **`0.145 ms`** (injected mock transport; **live network RTT unmeasured**) |

---

## 2. Verified Edge Cases (§4)

1. **Pre-Interruption Chunk Isolation:** Late chunks carrying the interrupted `utterance_id` are dropped silently by `pipeline.push_tts_chunk()` and cannot publish through `LiveKitVoiceEngineBridge`.
2. **Fresh Utterance Identity:** Subsequent turn (`Turn 2`) allocates a brand-new `utterance_id` (`assert len(new_utt_ids) == 2`).
3. **Wait-State Cancellation:** Cancelling while `ModelManager.execute_chat_with_fallback` is still awaiting (`delay_sec=0.3`) interrupts cleanly via `turn_cancel.wait_cancelled()` with zero TTS dispatch (`published_frames == []`).
4. **Hung Shutdown Bound:** Hanging `ws.close()` and `audio_source.aclose()` (`60.0 s` stall) complete worker shutdown inside `< 1.0 s` (`shutdown_timeout_sec=0.08`), recording timeouts in `cleanup_errors` without leaking tasks.

# Phase 3C.4D Step 2A: Latency & Stage Attribution Report

**Date:** `2026-11-28`  
**Accuracy Disclaimer:** All measured timings below come from injected `MOCK` / `INJECTED` SSE & WebSocket sources and loopback LiveKit SFU (`livekit-server` `127.0.0.1`). **Zero actual live provider timings were recorded.**

---

## 1. Stage-Separated Attribution (`StageTimingBreakdown`)

Extended `StageTimingBreakdown` ([livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py)) records distinct latency boundaries per turn without ever conflating full LLM completion with TTFT:

| Stage Boundary | `StageTimingBreakdown` Field | Meaning on Streaming Turns (`streaming_llm_used=True`) |
| :--- | :--- | :--- |
| Inbound audio frame processing | `audio_frame_processing_ms` | PCM frame normalization / ingest delay |
| STT delivery | `stt_delivery_ms` | Final EOT STT recognition delivery latency |
| First incremental LLM delta | `first_llm_delta_ms` & `llm_ttft_ms` | `GuardedOpenRouterRuntime.execute_stream` dispatch -> first assistant `delta_text` |
| Clause completion | `first_clause_emitted_ms`, `clauses_emitted` | Turn start -> first completed `ClauseChunk` pushed to TTS |
| First TTS audio chunk | `tts_first_chunk_ms` | TTS incremental session first 20 ms PCM16 frame latency |
| First LiveKit publication | `first_livekit_pub_ms`, `livekit_publish_ms` | Turn start -> first WebRTC audio frame captured on `LiveKitAudioSource` |
| Full turn completion | `complete_turn_ms` | Total end-to-end turn duration (`> first_livekit_pub_ms` when overlapping LLM + TTS) |
| Accounting & TTS mode | `llm_settlement_status`, `tts_session_mode`, `discarded_chars_on_cancel` | Audit fields stored internally (never exported as Prometheus labels) |

**Observed Offline Overlap Verification (`test_streaming_worker_tts_starts_before_llm_completes_and_excludes_reasoning_tools`):** First LiveKit frame published `> 50 ms` *before* the 180 ms delayed second sentence arrived (`first_llm_delta_ms < complete_turn_ms`).

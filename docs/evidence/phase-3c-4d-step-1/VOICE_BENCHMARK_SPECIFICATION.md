# Phase 3C.4D Step 1: Voice Qualification Benchmark Specification

**Date:** `2026-11-28`

---

## 1. Isolated Metric Definitions & Stage Attribution

 Implemented in `OfflineVoiceBenchmarkHarness` and `VoiceStreamingTurnAdapter` ([voice_model_qualification.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voice_model_qualification.py)):

### A. LLM-Only Metrics (Measured Independently of STT / TTS)
| Metric | Definition | Aggregation |
| :--- | :--- | :--- |
| **Time to First Token (`ttft_ms`)** | Elapsed ms from `GuardedOpenRouterRuntime.execute_stream` dispatch to first non-empty assistant `delta_text` chunk. | `p50`, `p95`, `p99`, `max` |
| **Inter-Token Latency (`inter_token_latencies_ms`)** | Delta ms between consecutive incremental `delta_text` chunks (`t_i - t_{i-1}`). | `p50`, `p95`, `p99`, `max` |
| **Token Throughput (`tokens_per_sec`)** | `completion_tokens / ((final_ms - ttft_ms) / 1000)` on completed settled turns. | `mean` |
| **Time to Final Token (`time_to_final_token_ms`)** | Dispatch to stream completion (`[DONE]` + authoritative SSE usage). | `p50`, `p95`, `p99` |
| **Tool-Call Decision Latency (`tool_call_decision_latency_ms`)** | Dispatch to first `StreamChunk.tool_calls` event when tools fire. | `p50`, `p95`, `p99` |
| **Cancellation Ack Latency (`cancellation_ack_ms`)** | Elapsed ms tracked on cancelled turn termination (`CancellationContext.cancel()`). | `p50`, `p95`, `max` |
| **Token Usage & Actual Cost** | Raw `prompt_tokens`, `completion_tokens`, `reasoning_tokens`, `cached_tokens`, `cache_write_tokens`, settled `confirmed_cost_usd` & `retained_ambiguous_usd`. | Exact sum |
| **Reliability Rates** | `failure_rate` and `incomplete_stream_rate` (missing terminal SSE usage, transport error, timeout). | Ratio (`0.0–1.0`) |

### B. Stage-Separated Integrated Voice Attribution
Every integrated end-to-end turn explicitly separates and reports means (`stage_attribution_means_ms`) and percentiles:
1. `stt_processing_ms` (STT finalization / partial delivery)
2. `model_manager_overhead_ms` (governance, credential, ceiling, reservation overhead)
3. `llm_provider_ttft_ms` (LLM provider TTFT alone)
4. `tts_first_audio_ms` (TTS synthesis TTFA)
5. `livekit_transport_playback_ms` (WebRTC capture, SFU publish, client playout)

Derived E2E metrics:
- `eou_to_first_llm_token_summary_ms` = `stt + model_manager + llm_ttft`
- `eou_to_first_tts_chunk_summary_ms` = `eou_to_first_llm_token + tts_first_audio`
- `eou_to_first_audible_audio_summary_ms` = `eou_to_first_tts_chunk + livekit_transport_playback`
- `e2e_completion_summary_ms`, `stale_barge_in_frames_rejected_total`, `peak_queue_depth`, `peak_memory_rss_mb`.

Synthetic `TransportMode.MOCK` / `INJECTED` runs carry `is_synthetic_offline=True` and `warning=SYNTHETIC_OFFLINE_BENCHMARK_ONLY` and are rejected by `evaluate_voice_qualification_gates`.

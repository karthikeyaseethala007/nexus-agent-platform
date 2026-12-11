# Nexus Agent Platform — Phase 3C.3: Performance Qualification Report

**Date:** `2026-11-27`  
**Critical Distinction (§7 & §8):** All numbers in Section 1 were measured strictly with **injected local test transports (`ScriptedWSConnection`, `InjectedVoiceLLMAdapter`, `IsolatedAudioSource`)** and synthetic `PCM_S16LE` sine frames. **These measurements confirm zero harness overhead bottlenecks, NOT live Deepgram/Cartesia/ElevenLabs/OpenRouter latencies.** Real-provider benchmarks remain disabled (`REAL_PROVIDER_BENCHMARKS_ENABLED=false`).

---

## 1. Observed Isolated Pipeline Stage Latencies (Injected Mock Transports)

Captured directly from `StageTimingBreakdown` on the local `Apple M5` (`16 GiB`, `Python 3.14.6`):

| Pipeline Stage | Observed Synthetic Value | Real-Provider Acceptance Target (§7) | Qualification Status |
| :--- | :--- | :--- | :--- |
| **Audio Frame Processing** (`audio_frame_processing_ms`) | `0.348 ms` | Sub-millisecond framing/resampling | `Measured (Synthetic)` |
| **STT Adapter Delivery** (`stt_delivery_ms`) | `0.340 ms` | Upstream cloud dependent | `Measured (Mock WSS)` |
| **LLM Turn Invocation (`ModelManager`)** (`llm_ttft_ms`) | `0.116 ms` | Provider dependent | `Measured (Injected LLM Adapter)` |
| **TTS First-Chunk Emission** (`tts_first_chunk_ms`) | `0.091 ms` | `p95 <= 400 ms` (Warm real TTS) | `Measured (Mock WSS)` / Target **Not tested live** |
| **LiveKit Publication Delay** (`livekit_publish_ms`) | `0.190 ms` | `< 5 ms` egress fence dispatch | `Measured (Real MediaEgressGate + Fake AudioSource)` |
| **Complete Synthetic Turn Latency** (`complete_turn_ms`) | `0.658 ms` | Conversational turn budget | `Measured (Injected End-to-End)` |
| **Multi-Layer Barge-In Cancellation** (`total_barge_in_ms`) | `0.145 ms` | `p95 < 250 ms` | `Measured (Mock WSS)` / Target **Not tested live** |
| **Queue Depth Post-Turn** (`queue_depth`) | `0` frames | Bounded, zero leak | `Verified` |
| **Worker Process RSS** (`memory_mb`) | `135.14 MiB` | Within host RAM ceiling | `Measured (psutil, no neural weights)` |

---

## 2. Requirements for Actual Real-Provider Qualification (§8)

To convert `Measured (Mock WSS)` into real acceptance evidence in Phase 3C.4:
1. Written authorization for non-production sandbox spend & API keys (`DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENROUTER_API_KEY`).
2. Explicitly enable `REAL_PROVIDER_BENCHMARKS_ENABLED=true` against [`benchmark_runner.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/benchmark_runner.py) (`>= 30` prompts/scenario across `1` and `2` simultaneous streams).
3. Record true `p50`, `p95`, and `p99` TTFA, RTF, and barge-in cancellation latencies alongside live network jitter.

# Nexus Agent Platform — Phase 3C.2: Performance Qualification & Benchmark Report

**Date:** `2026-11-27`  
**Accuracy Statement (§1 & §10 G3):** **ZERO paid Deepgram, Cartesia, or ElevenLabs API calls and ZERO neural model weights were executed in Phase 3C.2.** No real-provider latency numbers exist yet. All targets below remain unverified acceptance criteria pending explicit opt-in qualification.

---

## 1. Evidence Classification Summary

- **Implemented:** Metric collection (`VoiceObservabilityCollector`, `VoiceEngineMetricsExporter`) and opt-in real-provider runner ([`benchmark_runner.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/benchmark_runner.py) with `REAL_PROVIDER_BENCHMARKS_ENABLED=false` default).
- **Unit-tested:** Runner fails closed when opt-in flag is disabled or API keys are absent (`test_real_provider_benchmark_runner_refuses_without_opt_in`); incremental mock TTS TTFA/RTF/barge-in math verified (`test_cartesia_incremental_streaming_ttfa_rtf_and_cancel`, `test_metrics_percentiles_and_turn_pipeline`).
- **Mocked:** All streaming timings in unit tests came from synthetic `asyncio.sleep(...)` + `FakeWebSocketConnection` doubles (`is_mock` / fake sockets).
- **Not tested:** Actual Deepgram, Cartesia, ElevenLabs, or local neural speech latency, RTF, concurrency, or p50/p95/p99 curves.
- **Requires external approval:** Explicitly setting `REAL_PROVIDER_BENCHMARKS_ENABLED=true` with authorized non-production API keys for a qualification sweep (`N >= 30` prompts per bucket).

---

## 2. Qualification Target Ledger (§10 G4)

| Metric | Target | Current Phase 3C.2 Evidence Status |
| :--- | :--- | :--- |
| **Warm TTS TTFA** | `p95 <= 400 ms` | **Not tested live** (collection & `p50`/`p95`/`p99` math implemented; mocked tests verified pipeline wiring only) |
| **Speech Generation RTF** | `< 0.5` | **Not tested live** (`rtf` calculation verified against synthetic timing) |
| **Cancellation Latency** | `p95 < 250 ms` | **Not tested live** (in-memory fake WS & `AudioStreamingPipeline` queue flush verified in `< 50 ms` mock loop; upstream PSTN/SFU round-trip unmeasured) |
| **Initial Concurrency** | `2 simultaneous sessions` | **Not tested live** (pipeline & session manager support multi-session isolation; real network concurrency unmeasured) |
| **Queue Stability** | Zero unbounded growth | **Unit-tested** (`asyncio.Queue(maxsize=...)` + `PCM16FrameAccumulator` `max_buffer_bytes` verified to raise `SpeechBackpressureError` / `BufferError`) |
| **Session Isolation** | Zero cross-session leakage | **Unit & Postgres Integration-tested** (`(tenant_id, session_id)` keying + PostgreSQL `FORCE ROW LEVEL SECURITY` verified) |
| **Silent Fallback** | `0` | **Unit-tested** (`SpeechEngineRegistry` fails closed with `SpeechProviderFailureError`) |
| **Mock Leakage in Strict/Prod** | `0` | **Unit-tested** (`VoiceEngineConfig` & `SpeechEngineRegistry` block mocks unless explicitly permitted) |

# Nexus Agent Platform — Phase 3C.2: Decision Report

**Date:** `2026-11-27`  
**Phase:** `3C.2 — Real Speech Engine Adapters and Isolated R&D Qualification`  
**Overall Phase Decision:** **`CONDITIONAL GO`** — Isolated adapters, bounded audio pipeline, LiveKit `MediaEgressGate` bridge, PostgreSQL RLS persistence, Prometheus exporter, and automated unit + PostgreSQL integration tests (`23 passed in 1.02s`) are implemented and verified without modifying Phase 3B files; external real-provider benchmarks, legal clearances, and worker boot integration prerequisites remain before live call qualification.

---

## 1. Separated Domain Readiness Assessments (§14)

| Readiness Dimension | Decision | Verified Basis & Remaining Prerequisites |
| :--- | :--- | :--- |
| **1. Internal R&D implementation readiness** | **`GO`** | `DeepgramStreamingSTT`, `CartesiaStreamingTTS`, `ElevenLabsStreamingTTS`, `AudioStreamingPipeline`, `LiveKitVoiceEngineBridge`, `PostgresVoiceConsentRepository`, `PostgresSessionOwnershipValidator`, and `VoiceEngineMetricsExporter` are implemented cleanly under `poc/voice-agent/src/voice_engine/` and pass all 23 unit, PostgreSQL integration, and regression tests (`0` failures, `0` Phase 3B edits). |
| **2. Real-provider qualification readiness** | **`CONDITIONAL GO`** | Harness (`benchmark_runner.py`, `REAL_PROVIDER_BENCHMARKS_ENABLED=false` default) and all 3 provider adapters are tested against deterministic WebSocket doubles (including fixed ElevenLabs `output_format=pcm_<rate>` negotiation). **Prerequisite:** Explicit authorization + non-production sandbox API keys to execute live `N >= 30` latency/RTF/cancellation measurements. |
| **3. LiveKit integration readiness** | **`CONDITIONAL GO`** | `LiveKitVoiceEngineBridge` integrates `AudioStreamingPipeline` cleanly with Phase 3B `MediaEgressGate` and passed unit tests with `FakeLiveKitAudioSource`. **Prerequisite:** Wire into `LiveKitVoiceAgent` worker boot in Phase 3C.3 and run live SFU + CarrierMediaEdge room tests. |
| **4. Multi-session readiness** | **`NO-GO` (for local neural) / `CONDITIONAL GO` (control-plane)** | Bounded queues, per-tenant/global session caps, and PostgreSQL fencing are verified for control-plane & cloud APIs, **but** concurrent live multi-call testing is unexecuted, ElevenLabs `/stream-input` cancels via socket close, and local Apple M5 `16 GiB` host cannot sustain `>= 5` local neural sessions (`requires dedicated Linux CUDA host`). |
| **5. Commercial licensing readiness** | **`NO-GO`** | Existing cloud adapters carry `CLEARED_FOR_COMMERCIAL_REVIEW` pending legal DPA/data-retention execution; VoiceStudio remains `RESTRICTED` (`AGPL-3.0-only`, zero cleared catalog models, GPL codec notes). |
| **6. Staging readiness** | **`NO-GO`** | Staging deployment not authorized; live provider qualification, worker integration wiring, `/metrics` HTTP endpoint hookup, and migration runner inclusion pending. |
| **7. Production readiness** | **`NO-GO`** | Production deployment, commercial workflows, and real telephony calls remain unauthorized. |

---

## 2. Recommended Next Step

Authorize **Phase 3C.3 (Gated Non-Production Sandbox Qualification)**:
1. Grant non-production sandbox credentials and set `REAL_PROVIDER_BENCHMARKS_ENABLED=true` in an isolated sandbox to measure real `p50`/`p95`/`p99` TTFA, RTF, and barge-in cancellation latency across Deepgram, Cartesia, and ElevenLabs.
2. Obtain Legal sign-off on cloud vendor DPAs/ZDR policies and AGPL-3.0 architecture boundaries before any staging promotion.

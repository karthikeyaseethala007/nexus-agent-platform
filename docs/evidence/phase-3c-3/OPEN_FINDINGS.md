# Nexus Agent Platform — Phase 3C.3: Open Findings & Separate Authorizations Needed

**Date:** `2026-11-27`

---

## 1. Open Findings Register

| ID | Severity | Domain | Description | Recommended Remediation / Required Authorization |
| :--- | :--- | :--- | :--- | :--- |
| **F3C3-01** | **CRITICAL** | Real Provider Latency | **Live Provider & OpenRouter Qualification Unexecuted:** All Phase 3C.3 E2E runs used `ScriptedWSConnection` and `InjectedVoiceLLMAdapter`; `REAL_PROVIDER_BENCHMARKS_ENABLED` remains `false`. Live `p95 TTFA <= 400 ms`, `RTF < 0.5`, and `p95 cancel < 250 ms` under real network jitter are unverified. | Approve sandbox API budget/keys & set `REAL_PROVIDER_BENCHMARKS_ENABLED=true` in isolated Phase 3C.4 test run. |
| **F3C3-02** | **CRITICAL** | Commercial & Vendor Legal | **Vendor DPAs & Licensing Clearances Open:** Deepgram, Cartesia, ElevenLabs hold `CLEARED_FOR_COMMERCIAL_REVIEW` pending executed DPAs/ZDR opt-outs; VoiceStudio remains `RESTRICTED` and excluded from live paths. | Legal sign-off required prior to staging or commercial traffic. |
| **F3C3-03** | **HIGH** | Production Entrypoint Wiring | **`livekit_worker.py` (`src/core/`) Protected & Unmodified:** Per §10, `LiveKitVoiceEngineWorkerHost` lives additively in `src/voice_engine/livekit_worker_integration.py` (`nexus_voice_entrypoint` in `livekit_worker.py` was not switched over). | Authorize switching or flagging `livekit_worker.py` entrypoint + `/metrics` HTTP route (`server.py`) in future integration phase once live SFU + provider tests pass. |
| **F3C3-04** | **HIGH** | Live SFU & Carrier Media | **Live WebRTC & CarrierMediaEdge Audio Path Not Executed End-to-End:** Verified `LiveKitVoiceEngineBridge` + `MediaEgressGate` + PostgreSQL fencing locally, but not connected to a live `livekit-server` SFU process or CarrierMediaEdge simulator RTP/WebSocket stream. | Stand up local isolated `livekit-server` SFU room test in Phase 3C.4 without real PSTN calls. |
| **F3C3-05** | **MEDIUM** | Hardware / Local Neural | **Local Neural Multi-Call Inference Unsuitable on 16 GiB M5:** Only control-plane & cloud speech relay runs cleanly (`135.14 MiB` RSS) on Apple M5; any local neural multi-call deployment needs isolated Linux CUDA hosts. | Provision isolated Linux GPU inference nodes cleanly separated from LiveKit SFU & PostgreSQL before local neural multi-session load tests. |
| **F3C3-06** | **MEDIUM** | Synthetic Flag Note | **`StageTimingBreakdown.is_mock` Reflects Engine Declaration:** Real provider classes (`DeepgramStreamingSTT`, `CartesiaStreamingTTS`) report `capabilities().is_mock == False` even when an injected `ScriptedWSConnection` transport is used for tests. | Add explicit `using_injected_transport: bool` marker in `WorkerSessionSpec`/telemetry if real-vs-mocked runs ever share a metrics pipeline (`benchmark_runner` vs unit harness). |

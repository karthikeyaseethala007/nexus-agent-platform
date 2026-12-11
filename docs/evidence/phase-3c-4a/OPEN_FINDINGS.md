# Nexus Agent Platform — Phase 3C.4A: Open Findings & Blockers

**Date:** `2026-11-27`

---

## 1. Open Findings Register

| ID | Severity | Domain | Description | Recommended Next Step / Authorization Required |
| :--- | :--- | :--- | :--- | :--- |
| **F3C4A-01** | **CRITICAL** | Real Cloud Speech Qualification | **Paid Provider Transports Remain Injected/Mocked:** Local SFU WebRTC media, Opus encoding, `MediaEgressGate`, `ModelManager`, and PostgreSQL fencing were 100% real, **but** Deepgram STT, Cartesia TTS, ElevenLabs TTS, and OpenRouter used injected test doubles (`REAL_PROVIDER_BENCHMARKS_ENABLED` unset/`false`). Live WAN TTFA, RTF, and upstream cancel RTT remain unverified. | Separately authorize Phase 3C.4B sandbox API qualification with budgeted test keys (`REAL_PROVIDER_BENCHMARKS_ENABLED=true`). |
| **F3C4A-02** | **CRITICAL** | Commercial & Vendor Legal | **DPAs & Model Legal Sign-Off Pending:** Vendor DPAs/ZDR terms for Deepgram/Cartesia/ElevenLabs and AGPL-3.0 legal opinions for VoiceStudio remain open. | Legal/Compliance approval prior to any staging/commercial usage. |
| **F3C4A-03** | **HIGH** | Production Entrypoint Wiring | **Protected `src/core/livekit_worker.py` Preserved:** Production worker entrypoint still uses Phase 3B path; Phase 3C.4A used additive `LiveKitVoiceEngineWorkerHost`. | Authorize entrypoint cutover & `/metrics` HTTP wiring only after Phase 3C.4B passes live provider latency gates. |
| **F3C4A-04** | **HIGH** | PSTN / CarrierMediaEdge Integration | **Carrier-to-SFU-to-VoiceEngine End-to-End Telephony Deferred:** Real Twilio/Exotel PSTN calls are unauthorized; CarrierMediaEdge <-> live `LiveKitVoiceEngineWorkerHost` simulator soak test awaits Phase 3C.4B/C. | Run isolated CarrierMediaEdge WebSocket simulator + local SFU + Worker soak test after provider qualification. |
| **F3C4A-05** | **MEDIUM** | Telemetry Semantics | **`StageTimingBreakdown.is_mock` Reports Engine Declaration Under Injected WS:** `DeepgramStreamingSTT` / `CartesiaStreamingTTS` set `is_mock=False` even when `ws_connector` is `ScriptedWS`. | Add explicit `transport_mode` (`"injected_double"` vs `"live_wss"`) metadata on `StageTimingBreakdown` before Phase 3C.4B runs. |

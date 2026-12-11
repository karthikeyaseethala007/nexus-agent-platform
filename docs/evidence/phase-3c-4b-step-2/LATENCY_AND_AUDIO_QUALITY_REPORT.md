# Phase 3C.4B Step 2: Latency & Audio Quality Report

**Date:** `2026-11-27`  
**Live Measurement Posture:** **UNAVAILABLE — LIVE CALLS NOT EXECUTED**

---

## 1. Live Provider Telemetry Summary

| Stage / Metric | TransportMode | Measured Value | Status |
| :--- | :---: | :---: | :--- |
| Deepgram STT first interim & final transcript latency | `LIVE` | **UNAVAILABLE** | Blocked at preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `UNKNOWN_PROVIDER_PRICE`) |
| OpenRouter LLM TTFT & completion latency | `LIVE` | **UNAVAILABLE** | Blocked at preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `UNKNOWN_PROVIDER_PRICE`) |
| Cartesia TTS TTFA, chunk delivery, PCM16 integrity & RTF | `LIVE` | **UNAVAILABLE** | Blocked at preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `UNKNOWN_PROVIDER_PRICE`) |
| ElevenLabs TTS explicit `pcm_<rate>` TTFA, framing & completion | `LIVE` | **UNAVAILABLE** | Blocked at preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `UNKNOWN_PROVIDER_PRICE`) |
| Integrated live end-to-end first-audio latency & barge-in | Mixed / `LIVE` | **UNAVAILABLE** | Blocked at preflight; integrated live pipeline not run |

No synthetic or injected benchmark timings are presented as live provider measurements (§7).

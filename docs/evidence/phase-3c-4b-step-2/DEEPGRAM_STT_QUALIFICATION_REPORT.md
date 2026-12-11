# Phase 3C.4B Step 2: Deepgram STT Qualification Report

**Date:** `2026-11-27`  
**Decision:** **NO-GO** (Blocked at Preflight — Not Executed Live)  
**TransportMode:** Not executed live (`LIVE` gated closed)

---

## 1. Execution Status

Live sandbox qualification against Deepgram STT (`DeepgramStreamingSTT.DEEPGRAM_WSS_ENDPOINT`) was **NOT EXECUTED** due to mandatory §4 / §9 preflight stop conditions:
1. Missing CENTRAL non-production credential (`DEEPGRAM_API_KEY` / `NEXUS_SANDBOX_DEEPGRAM_API_KEY` -> `CREDENTIAL_SOURCE_UNCONFIGURED`).
2. Missing per-request/minute sandbox pricing in [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) and unconfigured reservation controller rate (`UNKNOWN_PROVIDER_PRICE`).
3. Live triple-lock closed (`LIVE_EXECUTION_DISABLED`).

---

## 2. Measurements

| Metric | Live Sandbox Result |
| :--- | :--- |
| Authenticated WebSocket connection success rate | **UNAVAILABLE — NOT EXECUTED** (`0` live attempts) |
| Connection setup latency (ms) | **UNAVAILABLE — NOT EXECUTED** |
| First interim result latency (ms) | **UNAVAILABLE — NOT EXECUTED** |
| Final transcript latency (ms) | **UNAVAILABLE — NOT EXECUTED** |
| Live upstream cancellation & stream closure | **UNAVAILABLE — NOT EXECUTED** (verified only with injected fake transport in Step 1 & 3C.2 unit suites) |

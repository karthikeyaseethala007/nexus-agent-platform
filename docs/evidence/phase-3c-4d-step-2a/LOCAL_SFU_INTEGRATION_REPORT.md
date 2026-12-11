# Phase 3C.4D Step 2A: Local Loopback LiveKit SFU Integration Report

**Date:** `2026-11-28`  
**Transport Mode Attribution:** Local loopback LiveKit SFU (`livekit-server` v1.13.11 bound to `127.0.0.1`) + injected `MOCK` LLM SSE stream + injected `CartesiaStreamingTTS` incremental WebSocket simulator (450Hz Turn 1, 1000Hz Turn 2). **Zero external calls.**

---

## 1. Verified Behavior (`test_local_sfu_incremental_streaming_publication_and_barge_in_cutover`)

1. **Incremental Audio Before Full LLM Completion:**  
   Turn 1 streamed Clause #1 (`"Streaming SFU clause one."`) at `+10 ms` while delaying Clause #2 (`" Delayed clause completes."`) by `+350 ms`. The WebRTC subscriber received decoded Turn 1 audio frames over real local SFU **in `< 330 ms`** — strictly before Turn 1's second clause arrived from the LLM stream.
2. **Client-Observed Cutover & Barge-In Ordering:**  
   `trigger_barge_in(reason="SFU_BARGE_CUTOVER")` interrupted Turn 1 (450Hz) and started Turn 2 (`"Turn two reply."`, 1000Hz). Client FFT spectral inspection confirmed Turn 2 1000Hz reception with `old_after_new == []` (zero stale 450Hz frames after first new-generation frame).
3. **Accounting & Tenant Isolation Under SFU Turn:**  
   Turn 2 settled idempotently via `OpenRouterSettlementLedger` (`llm_settlement_status == "SETTLED"`, `streaming_llm_used == True`), while `tenant-2b` retained `0` ledger entries and `0` audio frames.
4. **Clean Ephemeral Teardown:** Both WebRTC rooms disconnected and `livekit-server` process terminated cleanly after test completion.

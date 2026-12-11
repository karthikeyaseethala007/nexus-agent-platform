# Phase 3C.4D Step 1: Preliminary Voice Qualification Gates

**Date:** `2026-11-28`  
**Status Note (§6):** All gates below (`DEFAULT_VOICE_QUALIFICATION_GATES`, `is_proposed_engineering_gate=True`) are **proposed engineering acceptance thresholds**, NOT measured live results. No candidate model is claimed to pass them.

---

## 1. Proposed Thresholds (`VoiceQualificationGates`)

| Gate Category | Field in `VoiceQualificationGates` | Proposed Requirement |
| :--- | :--- | :--- |
| **LLM TTFT (p50 / p95)** | `llm_ttft_p50_max_ms`, `llm_ttft_p95_max_ms` | `p50 <= 250.0 ms`, `p95 <= 500.0 ms` |
| **LLM Inter-Token Cadence** | `inter_token_latency_p95_max_ms` | `p95 <= 100.0 ms` |
| **EOU to First Audible Audio** | `eou_to_first_audio_p50_max_ms`, `eou_to_first_audio_p95_max_ms` | `p50 <= 800.0 ms`, `p95 <= 1,200.0 ms` |
| **Barge-In Isolation** | `require_zero_stale_barge_in` | `0` stale-generation audio frames admitted after new utterance activation |
| **Cancellation** | `require_bounded_cancellation` | Bounded, observable cancellation ack verified under provider delay & disconnect |
| **Cost Controls** | `require_explicit_per_request_ceiling`, `require_authoritative_settlement` | Positive explicit `max_request_cost_usd` per call + authoritative idempotent usage settlement (`UNKNOWN` retains reservation) |
| **Security & Governance** | `require_live_only_and_tenant_creds`, `require_zero_mock_and_no_substitution` | `LIVE_ONLY`, tenant-scoped `CENTRAL`/`TENANT` credentials, zero mock fallback, zero silent model/provider substitution, zero `reasoning_details` / tool JSON spoken leaks |
| **Measurement Authenticity** | `real_provider_live_measurement` (in `evaluate_voice_qualification_gates`) | Must execute under `TransportMode.LIVE` (`is_live_measurement=True`, `is_synthetic_offline=False`) — synthetic/mock harness runs are hard-blocked from passing qualification (`qualified=False`). |

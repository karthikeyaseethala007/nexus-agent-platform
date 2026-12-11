# Nexus Agent Platform — Phase 3C.2: Open Findings & Required External Approvals

**Date:** `2026-11-27`

---

## 1. Open Findings Register

| ID | Severity | Area | Description | Recommended Remediation & Ownership |
| :--- | :--- | :--- | :--- | :--- |
| **F3C2-01** | **CRITICAL** | Live Speech Qualification | **No Live Provider Execution Yet:** Deepgram, Cartesia, and ElevenLabs adapters were verified against deterministic in-memory WebSocket doubles (`Mocked`). Live `p95 TTFA <= 400 ms`, `RTF < 0.5`, `p95 cancel < 250 ms`, and real error codes under network jitter remain **unmeasured**. | Authorize a gated opt-in test sweep (`REAL_PROVIDER_BENCHMARKS_ENABLED=true`) in an isolated non-production sandbox with sandbox API keys (`N >= 30` runs/bucket). |
| **F3C2-02** | **CRITICAL** | Commercial & Vendor Licensing | **Vendor DPAs & Model Legal Clearances Pending:** Provider adapters declare `CLEARED_FOR_COMMERCIAL_REVIEW` only; executed DPAs, retention/training opt-outs (`mip_opt_out`, ZDR), AGPL-3.0 legal clearance on isolated VoiceStudio, and commercial local weight audits remain open. | Legal/Compliance must issue written sign-off on vendor agreements before staging/commercial use; keep VoiceStudio disabled (`enabled=False`) outside R&D. |
| **F3C2-03** | **HIGH** | Phase 3B / Telephony Wiring | **Live Worker Wiring Deferred Intentionally:** `LiveKitVoiceAgent` (`src/core/livekit_agent.py`), `server.py`, and `factory.py` were intentionally left unmodified per §3/§13. Attaching `NexusVoiceRuntime` + `LiveKitVoiceEngineBridge` + `export_combined_prometheus_text()` to live worker startup awaits Phase 3C.3 authorization. | Wire `LiveKitVoiceEngineBridge` into LiveKit worker boot and `/metrics` endpoint in an authorized integration phase, running live SFU + CarrierMediaEdge soak tests. |
| **F3C2-04** | **HIGH** | Schema Migration Consolidation | **Additive DDL Needs Canonical Pipeline Integration:** `001_voice_consent_records.sql` runs cleanly via `apply_voice_engine_migrations()` against PostgreSQL 16.16, but `src/core/schema_migrations.py` was left untouched per §3. Future canonical deploys must run `apply_voice_engine_migrations()` or fold it into core migrations under DB-admin sign-off. | Sequence `apply_voice_engine_migrations` in deployment/CI migration runner during authorized staging prep. |
| **F3C2-05** | **MEDIUM** | Latency Micro-Detail | **ElevenLabs `/stream-input` Cancel Requires Socket Tear-Down:** Unlike Cartesia (`{"cancel": true}` preserving socket), ElevenLabs `/stream-input` cancels generation by closing the WebSocket (`supports_mid_stream_cancel=False`), adding ~1 TLS/WS reconnect RTT before the next turn unless migrated to `multi-stream-input`. | Measure reconnect penalty in Phase 3C.3 qualification; upgrade to `multi-stream-input` (`close_context`) if multi-turn barge-in TTFB spikes. |
| **F3C2-06** | **MEDIUM** | Hardware / Multi-Call | **16 GiB Apple M5 Unsuited for Local Neural Multi-Call Load:** Only safe for control-plane, cloud relay, and single-session R&D. | Provision isolated Linux CUDA GPU inference hosts (`>= 24 GiB` VRAM) separate from LiveKit SFU & PostgreSQL before local neural multi-call load testing. |

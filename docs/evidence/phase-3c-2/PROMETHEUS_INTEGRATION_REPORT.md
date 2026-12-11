# Nexus Agent Platform — Phase 3C.2: Prometheus Integration Report

**Source Module:** [`metrics_exporter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/metrics_exporter.py)  
**Core Registry Bridged:** `GLOBAL_METRICS` ([`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/observability.py))

---

## 1. Evidence Classification Summary

- **Implemented:** `VoiceEngineMetricsExporter`, singleton `get_voice_engine_metrics_exporter()`, bounded label sanitization (`_sanitize_bounded_label`), combined Prometheus text export (`export_combined_prometheus_text`), and `GLOBAL_METRICS` bridging.
- **Unit-tested:** Verified in [`test_phase3c2_voice_engine_adapters.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c2_voice_engine_adapters.py) (`test_prometheus_exporter_bounded_labels_and_idempotence`).
- **Mocked:** Synthetic `SpeechUsageMetrics` and error events fed in test suite (`psutil` read live RSS from process).
- **Integration-tested / Not tested:** Live Prometheus server `/metrics` scrape over production HTTP ingress NOT tested (production deployment modifications prohibited).
- **Requires external approval:** Wiring `export_combined_prometheus_text()` into staging/production HTTP metrics server (`server.py` / telemetry deployment).

---

## 2. Metric Coverage & Cardinality Safety (§8)

| Prometheus Series | Type | Bounded Labels | Maps To |
| :--- | :--- | :--- | :--- |
| `nexus_voice_tts_ttfa_seconds` | Histogram | `provider`, `operation` | `SpeechUsageMetrics.ttfa_ms` |
| `nexus_voice_stt_latency_seconds` | Histogram | `provider`, `operation` | `SpeechUsageMetrics.stt_latency_ms` |
| `nexus_voice_llm_ttft_seconds` | Histogram | `provider`, `operation` | `SpeechUsageMetrics.llm_ttft_ms` |
| `nexus_voice_turn_latency_seconds` | Histogram | `provider`, `operation` | `SpeechUsageMetrics.end_to_end_turn_ms` |
| `nexus_voice_tts_rtf` | Histogram | `provider`, `operation` | `SpeechUsageMetrics.rtf` |
| `nexus_voice_cancellation_latency_seconds` | Histogram | `provider`, `operation` | `SpeechUsageMetrics.cancellation_latency_ms` (+ mirrored to `GLOBAL_METRICS.barge_in_latency_seconds`) |
| `nexus_voice_engine_active_sessions` | Gauge | `provider` | Active session count |
| `nexus_voice_provider_active_streams` | Gauge | `provider` | Active upstream provider stream count |
| `nexus_voice_engine_queue_depth` | Gauge | `provider`, `operation` | Queue depth (+ mirrored to `GLOBAL_METRICS.audio_buffer_depth_frames`) |
| `nexus_voice_process_memory_mb` | Gauge | `provider` | Process RSS via `psutil.Process().memory_info().rss` |
| `nexus_voice_gpu_memory_mb` | Gauge | `provider` | Accelerator/GPU memory when supplied |
| `nexus_voice_provider_errors_total` / `timeouts` / `backpressure` / `saturation` | Counter | `provider`, `operation`, `result` | Categorized provider failures (+ mirrored to `GLOBAL_METRICS.errors_total`) |

**Security & Collector Safety:**
- Zero raw `tenant_id`, transcript strings, audio bytes, or credentials ever enter labels (`"secret_raw_tenant_xyz" not in prom` verified in unit tests).
- `get_voice_engine_metrics_exporter()` uses a module-level `_EXPORTER_LOCK` returning the exact same singleton instance across repeated worker initializations (`exp1 is exp2`), preventing duplicate collectors.

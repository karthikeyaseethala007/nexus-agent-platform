"""
Prometheus Metrics Exporter Bridging Phase 3C.2 Voice Engine Telemetry
to Nexus `GLOBAL_METRICS` (Phase 3C.2).

Security & Cardinality Guarantees:
- Never exposes raw tenant IDs, transcripts, audio bytes, or credentials.
- Bounded labels strictly constrained to (`provider`, `operation`, `result`).
- Singleton/idempotent collector registration guarantees repeated worker init
  never registers duplicate Prometheus series.
"""

from __future__ import annotations

import re
import threading
from typing import Dict, Optional, Tuple

import psutil

from src.core.observability import (
    GLOBAL_METRICS,
    MetricCounter,
    MetricGauge,
    MetricHistogram,
)
from src.voice_engine.contracts import SpeechUsageMetrics


_SAFE_BOUNDED_LABEL_RE = re.compile(r"^[a-z0-9_\-:]{1,48}$")


def _sanitize_bounded_label(val: Optional[str], default: str = "unknown") -> str:
    cleaned = (val or "").strip().lower()
    if not cleaned or not _SAFE_BOUNDED_LABEL_RE.match(cleaned):
        return default
    return cleaned


class VoiceEngineMetricsExporter:
    """Thread-safe idempotent Prometheus collector bridging VoiceEngine metrics & GLOBAL_METRICS."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.tts_ttfa_seconds = MetricHistogram(
            "nexus_voice_tts_ttfa_seconds",
            "TTS time to first audio in seconds",
            buckets=[0.05, 0.1, 0.2, 0.4, 0.6, 1.0, 2.0, 5.0],
        )
        self.stt_latency_seconds = MetricHistogram(
            "nexus_voice_stt_latency_seconds",
            "STT final transcript latency in seconds",
            buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
        )
        self.llm_ttft_seconds = MetricHistogram(
            "nexus_voice_llm_ttft_seconds",
            "LLM time to first token/response in seconds",
            buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
        )
        self.turn_latency_seconds = MetricHistogram(
            "nexus_voice_turn_latency_seconds",
            "End-to-end conversational turn latency in seconds",
            buckets=[0.2, 0.4, 0.8, 1.2, 2.0, 4.0, 8.0],
        )
        self.tts_rtf = MetricHistogram(
            "nexus_voice_tts_rtf",
            "TTS generation real-time factor",
            buckets=[0.1, 0.2, 0.35, 0.5, 0.75, 1.0, 2.0],
        )
        self.cancellation_latency_seconds = MetricHistogram(
            "nexus_voice_cancellation_latency_seconds",
            "Cooperative barge-in cancellation latency in seconds",
            buckets=[0.01, 0.025, 0.05, 0.1, 0.2, 0.25, 0.5, 1.0],
        )
        self.active_sessions = MetricGauge(
            "nexus_voice_engine_active_sessions",
            "Current active voice engine sessions by provider",
        )
        self.active_provider_streams = MetricGauge(
            "nexus_voice_provider_active_streams",
            "Current active upstream speech streams by provider",
        )
        self.queue_depth = MetricGauge(
            "nexus_voice_engine_queue_depth",
            "Last observed queue depth by operation",
        )
        self.memory_mb = MetricGauge(
            "nexus_voice_process_memory_mb",
            "Voice runtime process RSS memory footprint in MiB",
        )
        self.gpu_memory_mb = MetricGauge(
            "nexus_voice_gpu_memory_mb",
            "Observed GPU/accelerator memory footprint in MiB when available",
        )
        self.provider_errors_total = MetricCounter(
            "nexus_voice_provider_errors_total",
            "Total speech provider failures by provider, operation, and result",
        )
        self.provider_timeouts_total = MetricCounter(
            "nexus_voice_provider_timeouts_total",
            "Total speech provider timeouts by provider and operation",
        )
        self.backpressure_events_total = MetricCounter(
            "nexus_voice_backpressure_events_total",
            "Total queue or concurrency backpressure events by provider and operation",
        )
        self.provider_saturation_total = MetricCounter(
            "nexus_voice_provider_saturation_total",
            "Total upstream concurrency saturation rejections by provider",
        )

    def record_usage_metrics(self, metrics: SpeechUsageMetrics) -> None:
        provider = _sanitize_bounded_label(metrics.engine_id)
        operation = _sanitize_bounded_label(metrics.operation.value)
        transport_mode = _sanitize_bounded_label(metrics.transport_mode.value)

        if metrics.ttfa_ms is not None:
            self.tts_ttfa_seconds.observe(
                metrics.ttfa_ms / 1000.0,
                provider=provider,
                operation=operation,
                transport_mode=transport_mode,
            )
        if metrics.stt_latency_ms is not None:
            self.stt_latency_seconds.observe(
                metrics.stt_latency_ms / 1000.0,
                provider=provider,
                operation=operation,
                transport_mode=transport_mode,
            )
        if metrics.llm_ttft_ms is not None:
            self.llm_ttft_seconds.observe(
                metrics.llm_ttft_ms / 1000.0,
                provider=provider,
                operation=operation,
                transport_mode=transport_mode,
            )
        if metrics.end_to_end_turn_ms is not None:
            self.turn_latency_seconds.observe(
                metrics.end_to_end_turn_ms / 1000.0,
                provider=provider,
                operation=operation,
                transport_mode=transport_mode,
            )
        if metrics.rtf is not None:
            self.tts_rtf.observe(
                metrics.rtf,
                provider=provider,
                operation=operation,
                transport_mode=transport_mode,
            )
        if metrics.cancellation_latency_ms is not None:
            cancel_sec = metrics.cancellation_latency_ms / 1000.0
            self.cancellation_latency_seconds.observe(
                cancel_sec,
                provider=provider,
                operation=operation,
                transport_mode=transport_mode,
            )
            # Mirror into existing GLOBAL_METRICS without tenant cardinality explosion
            GLOBAL_METRICS.barge_in_latency_seconds.observe(cancel_sec)

        self.queue_depth.set(
            float(metrics.queue_depth),
            provider=provider,
            operation=operation,
            transport_mode=transport_mode,
        )
        GLOBAL_METRICS.audio_buffer_depth_frames.set(float(metrics.queue_depth), provider=provider)

        rss_mb = metrics.memory_mb
        if rss_mb is None:
            rss_mb = psutil.Process().memory_info().rss / (1024.0 * 1024.0)
        self.memory_mb.set(round(rss_mb, 2), provider=provider)
        if metrics.gpu_memory_mb is not None:
            self.gpu_memory_mb.set(round(metrics.gpu_memory_mb, 2), provider=provider)

    def record_error(self, *, provider: str, operation: str, result: str) -> None:
        p = _sanitize_bounded_label(provider)
        op = _sanitize_bounded_label(operation)
        res = _sanitize_bounded_label(result)
        self.provider_errors_total.inc(provider=p, operation=op, result=res)
        if res == "timeout":
            self.provider_timeouts_total.inc(provider=p, operation=op)
        elif res == "backpressure":
            self.backpressure_events_total.inc(provider=p, operation=op)
        elif res == "saturated":
            self.provider_saturation_total.inc(provider=p)
        GLOBAL_METRICS.errors_total.inc(error_type=f"{p}_{res}")

    def set_session_counts(self, *, provider: str, active_sessions: int, active_streams: int) -> None:
        p = _sanitize_bounded_label(provider)
        self.active_sessions.set(float(active_sessions), provider=p)
        self.active_provider_streams.set(float(active_streams), provider=p)

    def export_voice_prometheus_text(self) -> str:
        """Exports deduplicated Phase 3C.2 VoiceEngine series in Prometheus 0.0.4 text format."""
        lines = []

        def fmt(labels: Tuple[Tuple[str, str], ...]) -> str:
            if not labels:
                return ""
            return "{" + ",".join(f'{k}="{v}"' for k, v in labels) + "}"

        for counter in (
            self.provider_errors_total,
            self.provider_timeouts_total,
            self.backpressure_events_total,
            self.provider_saturation_total,
        ):
            lines.append(f"# HELP {counter.name} {counter.help_text}")
            lines.append(f"# TYPE {counter.name} counter")
            with counter._lock:
                for labels, val in sorted(counter.values.items()):
                    lines.append(f"{counter.name}{fmt(labels)} {val}")

        for gauge in (
            self.active_sessions,
            self.active_provider_streams,
            self.queue_depth,
            self.memory_mb,
            self.gpu_memory_mb,
        ):
            lines.append(f"# HELP {gauge.name} {gauge.help_text}")
            lines.append(f"# TYPE {gauge.name} gauge")
            with gauge._lock:
                for labels, val in sorted(gauge.values.items()):
                    lines.append(f"{gauge.name}{fmt(labels)} {val}")

        for hist in (
            self.tts_ttfa_seconds,
            self.stt_latency_seconds,
            self.llm_ttft_seconds,
            self.turn_latency_seconds,
            self.tts_rtf,
            self.cancellation_latency_seconds,
        ):
            lines.append(f"# HELP {hist.name} {hist.help_text}")
            lines.append(f"# TYPE {hist.name} histogram")
            with hist._lock:
                for labels, bcounts in sorted(hist.counts.items()):
                    ldict = dict(labels)
                    cum = 0
                    for b in hist.buckets:
                        cum += bcounts.get(b, 0)
                        blabels = tuple(sorted({**ldict, "le": str(b)}.items()))
                        lines.append(f"{hist.name}_bucket{fmt(blabels)} {cum}")
                    inf_labels = tuple(sorted({**ldict, "le": "+Inf"}.items()))
                    lines.append(f"{hist.name}_bucket{fmt(inf_labels)} {hist.total_counts[labels]}")
                    lines.append(f"{hist.name}_sum{fmt(labels)} {hist.sums[labels]}")
                    lines.append(f"{hist.name}_count{fmt(labels)} {hist.total_counts[labels]}")

        return "\n".join(lines) + "\n"

    def export_combined_prometheus_text(self) -> str:
        """Combines Nexus GLOBAL_METRICS text with Phase 3C.2 voice-engine text without duplicate names."""
        return GLOBAL_METRICS.export_prometheus_text() + self.export_voice_prometheus_text()


_EXPORTER_LOCK = threading.Lock()
_GLOBAL_VOICE_EXPORTER: Optional[VoiceEngineMetricsExporter] = None


def get_voice_engine_metrics_exporter() -> VoiceEngineMetricsExporter:
    """Idempotent process-singleton accessor avoiding duplicate Prometheus collectors."""
    global _GLOBAL_VOICE_EXPORTER
    with _EXPORTER_LOCK:
        if _GLOBAL_VOICE_EXPORTER is None:
            _GLOBAL_VOICE_EXPORTER = VoiceEngineMetricsExporter()
        return _GLOBAL_VOICE_EXPORTER

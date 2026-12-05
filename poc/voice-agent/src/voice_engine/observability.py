"""
Real-Time Voice Engine Observability, Percentile Aggregation & PII/Credential Redaction (Phase 3C.1).

Reuses Nexus's canonical redaction and tenant-label sanitization utilities from
`src.core.observability` and `src.core.security`. Never logs raw audio bytes,
API credentials, or unredacted transcripts.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from src.core.observability import (
    hash_pii,
    sanitize_telemetry_value,
    sanitize_tenant_id,
    scrub_sensitive_string,
)
from src.core.security import VoiceSecurityValidator
from src.voice_engine.contracts import SpeechUsageMetrics


@dataclass(frozen=True)
class PercentileSummary:
    count: int
    p50: Optional[float]
    p95: Optional[float]
    p99: Optional[float]
    max_val: Optional[float]


def compute_percentiles(samples: List[float]) -> PercentileSummary:
    """Computes nearest-rank p50, p95, p99 from positive numeric samples."""
    if not samples:
        return PercentileSummary(count=0, p50=None, p95=None, p99=None, max_val=None)
    ordered = sorted(samples)
    n = len(ordered)

    def _pick(pct: float) -> float:
        idx = max(0, min(n - 1, math.ceil(pct * n) - 1))
        return round(ordered[idx], 3)

    return PercentileSummary(
        count=n,
        p50=_pick(0.50),
        p95=_pick(0.95),
        p99=_pick(0.99),
        max_val=round(ordered[-1], 3),
    )


def redact_transcript_for_telemetry(transcript: Optional[str]) -> Tuple[str, str, List[str]]:
    """
    Returns `(redacted_text, deterministic_hash, detected_pii_categories)`
    using Nexus VoiceSecurityValidator + scrub_sensitive_string.
    """
    raw = transcript or ""
    redacted, items = VoiceSecurityValidator.redact_pii(raw)
    cleaned = scrub_sensitive_string(redacted)
    if cleaned != redacted and "SECRET_OR_URL" not in items:
        items.append("SECRET_OR_URL")
    return cleaned, hash_pii(raw), items


def safe_voice_log_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Redacts credentials, PII, transcripts, and strips any raw audio binary buffers
    before emitting structured telemetry or logs.
    """
    sanitized: Dict[str, Any] = {}
    for raw_key, val in payload.items():
        key = str(raw_key)
        key_lower = key.lower()
        if isinstance(val, (bytes, bytearray, memoryview)) or "audio" in key_lower:
            if isinstance(val, (bytes, bytearray, memoryview)):
                sanitized[key] = f"[REDACTED_AUDIO_BYTES:{len(val)}]"
                continue
        if key_lower in ("transcript", "text", "prompt", "utterance"):
            cleaned, digest, _ = redact_transcript_for_telemetry(str(val))
            sanitized[key] = cleaned
            sanitized[f"{key}_sha256_16"] = digest
            continue
        sanitized[key] = sanitize_telemetry_value(key, val)
    return sanitized


class VoiceObservabilityCollector:
    """Thread-safe collector for real-time voice latency, RTF, cancellation, and resource metrics."""

    def __init__(self, *, max_samples_per_series: int = 2000) -> None:
        self._lock = threading.Lock()
        self._max_samples = max_samples_per_series
        self._ttfa_ms: List[float] = []
        self._stt_latency_ms: List[float] = []
        self._llm_ttft_ms: List[float] = []
        self._tts_latency_ms: List[float] = []
        self._end_to_end_turn_ms: List[float] = []
        self._rtf: List[float] = []
        self._cancellation_latency_ms: List[float] = []
        self._last_queue_depth: Dict[str, int] = {}
        self._last_memory_mb: Optional[float] = None
        self._last_gpu_memory_mb: Optional[float] = None
        self._records: List[SpeechUsageMetrics] = []

    def _append_bounded(self, target: List[float], value: Optional[float]) -> None:
        if value is None:
            return
        target.append(float(value))
        if len(target) > self._max_samples:
            del target[0 : len(target) - self._max_samples]

    def record(self, metrics: SpeechUsageMetrics) -> Dict[str, Any]:
        """Stores metric samples and returns a redacted telemetry snapshot."""
        safe_tenant = sanitize_tenant_id(metrics.tenant_id)
        with self._lock:
            self._append_bounded(self._ttfa_ms, metrics.ttfa_ms)
            self._append_bounded(self._stt_latency_ms, metrics.stt_latency_ms)
            self._append_bounded(self._llm_ttft_ms, metrics.llm_ttft_ms)
            self._append_bounded(self._tts_latency_ms, metrics.tts_latency_ms)
            self._append_bounded(self._end_to_end_turn_ms, metrics.end_to_end_turn_ms)
            self._append_bounded(self._rtf, metrics.rtf)
            self._append_bounded(self._cancellation_latency_ms, metrics.cancellation_latency_ms)
            self._last_queue_depth[metrics.session_id] = metrics.queue_depth
            if metrics.memory_mb is not None:
                self._last_memory_mb = metrics.memory_mb
            if metrics.gpu_memory_mb is not None:
                self._last_gpu_memory_mb = metrics.gpu_memory_mb
            self._records.append(metrics)
            if len(self._records) > self._max_samples:
                self._records = self._records[-self._max_samples :]

        return safe_voice_log_payload(
            {
                "tenant_id": safe_tenant,
                "agent_id": metrics.agent_id,
                "session_id": metrics.session_id,
                "correlation_id": metrics.correlation_id,
                "operation": metrics.operation.value,
                "engine_id": metrics.engine_id,
                "model_id": metrics.model_id,
                "is_mock": metrics.is_mock,
                "transport_mode": metrics.transport_mode.value,
                "ttfa_ms": metrics.ttfa_ms,
                "tts_latency_ms": metrics.tts_latency_ms,
                "end_to_end_turn_ms": metrics.end_to_end_turn_ms,
                "rtf": metrics.rtf,
                "cancellation_latency_ms": metrics.cancellation_latency_ms,
                "queue_depth": metrics.queue_depth,
                "redacted_transcript_hash": metrics.redacted_transcript_hash,
            }
        )

    @staticmethod
    def _summarize_records(records: List[SpeechUsageMetrics]) -> Dict[str, Any]:
        return {
            "total_records": len(records),
            "ttfa_ms": compute_percentiles([float(r.ttfa_ms) for r in records if r.ttfa_ms is not None]),
            "stt_latency_ms": compute_percentiles([float(r.stt_latency_ms) for r in records if r.stt_latency_ms is not None]),
            "llm_ttft_ms": compute_percentiles([float(r.llm_ttft_ms) for r in records if r.llm_ttft_ms is not None]),
            "tts_latency_ms": compute_percentiles([float(r.tts_latency_ms) for r in records if r.tts_latency_ms is not None]),
            "end_to_end_turn_ms": compute_percentiles([float(r.end_to_end_turn_ms) for r in records if r.end_to_end_turn_ms is not None]),
            "rtf": compute_percentiles([float(r.rtf) for r in records if r.rtf is not None]),
            "cancellation_latency_ms": compute_percentiles(
                [float(r.cancellation_latency_ms) for r in records if r.cancellation_latency_ms is not None]
            ),
        }

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            grouped: Dict[str, List[SpeechUsageMetrics]] = {}
            for rec in self._records:
                mode_key = rec.transport_mode.value
                grouped.setdefault(mode_key, []).append(rec)

            by_transport_mode = {
                mode_key: self._summarize_records(recs)
                for mode_key, recs in sorted(grouped.items())
            }
            transport_mode_counts = {
                mode_key: len(recs)
                for mode_key, recs in sorted(grouped.items())
            }
            return {
                "total_records": len(self._records),
                "ttfa_ms": compute_percentiles(list(self._ttfa_ms)),
                "stt_latency_ms": compute_percentiles(list(self._stt_latency_ms)),
                "llm_ttft_ms": compute_percentiles(list(self._llm_ttft_ms)),
                "tts_latency_ms": compute_percentiles(list(self._tts_latency_ms)),
                "end_to_end_turn_ms": compute_percentiles(list(self._end_to_end_turn_ms)),
                "rtf": compute_percentiles(list(self._rtf)),
                "cancellation_latency_ms": compute_percentiles(list(self._cancellation_latency_ms)),
                "active_queue_depths": dict(self._last_queue_depth),
                "last_memory_mb": self._last_memory_mb,
                "last_gpu_memory_mb": self._last_gpu_memory_mb,
                "transport_mode_counts": transport_mode_counts,
                "by_transport_mode": by_transport_mode,
            }

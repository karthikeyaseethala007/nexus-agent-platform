"""Production-grade Observability, Telemetry, and Tracing Architecture for Nexus Voice Agent.

Provides:
1. Application metrics: session start rate, active sessions, session duration, errors.
2. Database persistence metrics: operation latencies, pool active/idle/waiting, lock grant/rejection.
3. Media processing metrics: audio frame duration, buffer depth, barge-in detection latency.
4. Security metrics: token issuance, webhook verification, replay attacks, unauthorized access.
5. Multi-tenant aggregation: tenant-safe metric labels with strict cardinality controls.
6. Prometheus text exposition format generator.
7. OpenTelemetry tracing design, context propagation, and strict PII/secret redaction.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


from src.core.db_config import redact_db_url


# Regex for safe tenant label validation to prevent cardinality injection
_TENANT_SAFE_REGEX = re.compile(r"^[a-zA-Z0-9_\-]{1,64}$")
_PHONE_REGEX = re.compile(r"(\+?\d{1,3})?[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{4}")
_BEARER_REGEX = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_QUERY_TOKEN_REGEX = re.compile(r"([?&](?:token|stream_token|access_token)=)[^&\s\"']+", re.IGNORECASE)
_SECRET_TOKEN_VALUE_REGEX = re.compile(r"\b(sk-or-v1-[A-Za-z0-9]{10,}|sk-[A-Za-z0-9\-_]{16,}|AKIA[0-9A-Z]{16})\b")

_SENSITIVE_KEY_TOKENS = (
    "password",
    "passwd",
    "secret",
    "token",
    "key",
    "dsn",
    "uri",
    "url",
    "conninfo",
    "authorization",
    "auth_header",
    "cookie",
    "credential",
    "reasoning_details",
    "raw_provider_error",
    "error_payload",
    "private",
)


def scrub_sensitive_string(text: str) -> str:
    """Redacts DB URLs/passwords, Bearer tokens, URL query tokens, and API keys from arbitrary strings."""
    cleaned = redact_db_url(text)
    cleaned = _BEARER_REGEX.sub(r"\1[REDACTED_TOKEN]", cleaned)
    cleaned = _QUERY_TOKEN_REGEX.sub(r"\1[REDACTED_TOKEN]", cleaned)
    cleaned = _SECRET_TOKEN_VALUE_REGEX.sub("[REDACTED_CREDENTIAL]", cleaned)
    return cleaned


def sanitize_telemetry_value(key: str, value: Any) -> Any:
    """Recursively scrubs PII, credentials, URLs/DSNs, and reasoning_details."""
    key_lower = key.lower()
    if "phone" in key_lower or "number" in key_lower or "recipient" in key_lower:
        return mask_phone_number(str(value))
    if "transcript" in key_lower or "prompt" in key_lower:
        return hash_pii(str(value))
    if any(tok in key_lower for tok in _SENSITIVE_KEY_TOKENS):
        return "[REDACTED_CREDENTIAL]"

    if isinstance(value, dict):
        return {str(k): sanitize_telemetry_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_telemetry_value(key, item) for item in value]
    if isinstance(value, str):
        return scrub_sensitive_string(value)
    return value


def sanitize_tenant_id(tenant_id: Optional[str]) -> str:
    """Ensures tenant_id conforms to safe metric label bounds, preventing cardinality explosion."""
    if not tenant_id or not _TENANT_SAFE_REGEX.match(tenant_id):
        return "unknown_or_invalid"
    return tenant_id


def mask_phone_number(phone_number: Optional[str]) -> str:
    """Masks phone number to protect customer PII while preserving carrier routing diagnostics."""
    if not phone_number:
        return "[EMPTY]"
    clean = phone_number.strip().replace(" ", "").replace("-", "")
    if len(clean) >= 6:
        # e.g., +15551234567 -> +1555****4567
        return f"{clean[:5]}****{clean[-4:]}"
    return "****"


def hash_pii(text: Optional[str]) -> str:
    """Computes deterministic SHA-256 hash for PII tracking without persisting raw plaintext."""
    if not text:
        return "empty"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@dataclass
class MetricCounter:
    name: str
    help_text: str
    values: Dict[Tuple[Tuple[str, str], ...], float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(sorted((k, str(v)) for k, v in labels.items()))
        with self._lock:
            self.values[key] = self.values.get(key, 0.0) + amount


@dataclass
class MetricGauge:
    name: str
    help_text: str
    values: Dict[Tuple[Tuple[str, str], ...], float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set(self, value: float, **labels: str) -> None:
        key = tuple(sorted((k, str(v)) for k, v in labels.items()))
        with self._lock:
            self.values[key] = float(value)

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(sorted((k, str(v)) for k, v in labels.items()))
        with self._lock:
            self.values[key] = self.values.get(key, 0.0) + amount

    def dec(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(sorted((k, str(v)) for k, v in labels.items()))
        with self._lock:
            self.values[key] = self.values.get(key, 0.0) - amount


@dataclass
class MetricHistogram:
    name: str
    help_text: str
    buckets: List[float]
    counts: Dict[Tuple[Tuple[str, str], ...], Dict[float, int]] = field(default_factory=dict)
    sums: Dict[Tuple[Tuple[str, str], ...], float] = field(default_factory=dict)
    total_counts: Dict[Tuple[Tuple[str, str], ...], int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def observe(self, value: float, **labels: str) -> None:
        key = tuple(sorted((k, str(v)) for k, v in labels.items()))
        with self._lock:
            if key not in self.counts:
                self.counts[key] = {b: 0 for b in self.buckets}
                self.sums[key] = 0.0
                self.total_counts[key] = 0

            self.sums[key] += value
            self.total_counts[key] += 1
            for b in self.buckets:
                if value <= b:
                    self.counts[key][b] += 1


class NexusMetricsRegistry:
    """Thread-safe Prometheus metrics registry for Nexus Voice Agent runtime."""

    def __init__(self):
        self._lock = threading.Lock()
        
        # 1. Application Metrics
        self.sessions_total = MetricCounter(
            "nexus_voice_sessions_total",
            "Total number of initiated voice agent sessions by status and carrier",
        )
        self.active_sessions = MetricGauge(
            "nexus_voice_active_sessions",
            "Current number of active voice agent sessions by tenant",
        )
        self.session_duration_seconds = MetricHistogram(
            "nexus_voice_session_duration_seconds",
            "Total session duration in seconds",
            buckets=[1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0],
        )
        self.errors_total = MetricCounter(
            "nexus_voice_errors_total",
            "Total count of runtime errors partitioned by tenant and error type",
        )

        # 2. Database Persistence & Pool Metrics
        self.db_op_duration_seconds = MetricHistogram(
            "nexus_telephony_db_op_duration_seconds",
            "Latency of persistence database operations in seconds",
            buckets=[0.001, 0.005, 0.010, 0.025, 0.050, 0.100, 0.250, 0.500, 1.0],
        )
        self.db_pool_active_connections = MetricGauge(
            "nexus_telephony_pool_connections_active",
            "Number of active connections currently checked out from pool",
        )
        self.db_pool_idle_connections = MetricGauge(
            "nexus_telephony_pool_connections_idle",
            "Number of available idle connections ready in pool",
        )
        self.db_pool_requests_waiting = MetricGauge(
            "nexus_telephony_pool_requests_waiting",
            "Number of threads/coroutines blocked waiting for a connection",
        )
        self.db_lock_acquisitions_total = MetricCounter(
            "nexus_telephony_lock_acquisitions_total",
            "Count of recipient lock attempts by outcome (granted, rejected_in_flight, error)",
        )

        # 3. Media Processing Metrics
        self.audio_frame_duration_seconds = MetricHistogram(
            "nexus_media_audio_frame_duration_seconds",
            "Duration to process a 20ms audio frame by codec/resampler operation",
            buckets=[0.0005, 0.001, 0.002, 0.005, 0.010, 0.020],
        )
        self.barge_in_latency_seconds = MetricHistogram(
            "nexus_media_barge_in_latency_seconds",
            "Latency from user voice activity detection to speech cutoff and audio buffer drain",
            buckets=[0.010, 0.025, 0.050, 0.100, 0.200, 0.500],
        )
        self.audio_buffer_depth_frames = MetricGauge(
            "nexus_media_audio_buffer_depth_frames",
            "Current depth of outbound audio jitter buffer in frames",
        )
        self.egress_gate_closures_total = MetricCounter(
            "nexus_media_egress_gate_closures_total",
            "Count of media egress gate closures by carrier and reason",
        )
        self.egress_sends_rejected_total = MetricCounter(
            "nexus_media_egress_sends_rejected_total",
            "Count of rejected media egress send attempts by carrier and stage",
        )
        self.egress_send_cancellations_total = MetricCounter(
            "nexus_media_egress_send_cancellations_total",
            "Count of in-flight media egress sends cancelled at gate closure by carrier",
        )
        self.egress_send_timeouts_total = MetricCounter(
            "nexus_media_egress_send_timeouts_total",
            "Count of timed-out media egress sends by carrier",
        )
        self.egress_cleanup_timeouts_total = MetricCounter(
            "nexus_media_egress_cleanup_timeouts_total",
            "Count of egress drain/cleanup timeouts during shutdown by carrier",
        )
        self.egress_in_flight_at_shutdown = MetricHistogram(
            "nexus_media_egress_in_flight_at_shutdown",
            "Number of in-flight sends registered when egress gate closes",
            buckets=[0.0, 1.0, 2.0, 5.0, 10.0, 25.0],
        )
        self.egress_drain_duration_seconds = MetricHistogram(
            "nexus_media_egress_drain_duration_seconds",
            "Duration of egress gate cancellation and drain during shutdown",
            buckets=[0.001, 0.005, 0.025, 0.1, 0.5, 1.0, 2.0],
        )

        # 4. Security & Authorization Metrics
        self.token_requests_total = MetricCounter(
            "nexus_security_token_requests_total",
            "Count of WebRTC JWT token requests by outcome",
        )
        self.webhook_verifications_total = MetricCounter(
            "nexus_security_webhook_verifications_total",
            "Count of incoming carrier webhooks by carrier and signature verification outcome",
        )
        self.replay_attacks_total = MetricCounter(
            "nexus_security_replay_attacks_total",
            "Count of rejected duplicate webhook replay attempts",
        )
        self.unauthorized_access_total = MetricCounter(
            "nexus_security_unauthorized_access_total",
            "Count of rejected unauthorized API or resource access attempts",
        )

        # 5. Text-Agent Operational Metrics (low-cardinality labels only)
        self.text_turns_total = MetricCounter(
            "nexus_text_turns_total",
            "Total text-agent turns by outcome",
        )
        self.text_recovery_outcomes_total = MetricCounter(
            "nexus_text_recovery_outcomes_total",
            "Total text-agent durable recovery outcomes by state",
        )
        self.text_turn_duration_seconds = MetricHistogram(
            "nexus_text_turn_duration_seconds",
            "End-to-end text-agent turn duration in seconds",
            buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 5.0, 15.0, 30.0, 60.0, 120.0],
        )
        self.text_lock_wait_duration_seconds = MetricHistogram(
            "nexus_text_lock_wait_duration_seconds",
            "Session-lock wait duration in seconds",
            buckets=[0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 15.0],
        )
        self.text_model_duration_seconds = MetricHistogram(
            "nexus_text_model_duration_seconds",
            "Model execution duration per text turn in seconds",
            buckets=[0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 15.0, 30.0],
        )
        self.text_tool_duration_seconds = MetricHistogram(
            "nexus_text_tool_duration_seconds",
            "Tool dispatch duration per text turn in seconds",
            buckets=[0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 15.0, 30.0],
        )
        self.text_cleanup_failures_total = MetricCounter(
            "nexus_text_cleanup_failures_total",
            "Count of text-agent lock or resource cleanup failures by error_type",
        )

        # 6. Maintenance Runner Operational Metrics (low-cardinality labels only)
        self.maintenance_cycles_total = MetricCounter(
            "nexus_maintenance_cycles_total",
            "Total maintenance runner cycles by outcome",
        )
        self.maintenance_reconciled_workers_total = MetricCounter(
            "nexus_maintenance_reconciled_workers_total",
            "Total stale workers reconciled by maintenance runner",
        )
        self.maintenance_recovered_sessions_total = MetricCounter(
            "nexus_maintenance_recovered_sessions_total",
            "Total stale sessions recovered by maintenance runner",
        )
        self.maintenance_recovered_executions_total = MetricCounter(
            "nexus_maintenance_recovered_executions_total",
            "Total stale tool executions transitioned to UNKNOWN by maintenance runner",
        )
        self.maintenance_cycle_duration_seconds = MetricHistogram(
            "nexus_maintenance_cycle_duration_seconds",
            "Maintenance runner cycle duration in seconds",
            buckets=[0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 15.0, 30.0, 60.0],
        )

    def update_pool_stats(self, stats: Dict[str, Any]) -> None:
        """Updates connection pool gauges from psycopg_pool stats dict."""
        if not stats:
            return
        total = stats.get("pool_size", 0)
        available = stats.get("pool_available", 0)
        active = max(0, total - available)
        waiting = stats.get("requests_waiting", 0)

        self.db_pool_active_connections.set(active)
        self.db_pool_idle_connections.set(available)
        self.db_pool_requests_waiting.set(waiting)

    def export_prometheus_text(self) -> str:
        """Renders all registered metrics in standard Prometheus 0.0.4 text format."""
        lines = []

        # Helper to format metric series
        def format_labels(label_tuples: Tuple[Tuple[str, str], ...]) -> str:
            if not label_tuples:
                return ""
            inner = ",".join(f'{k}="{v}"' for k, v in label_tuples)
            return f"{{{inner}}}"

        # Counters
        for counter in [
            self.sessions_total,
            self.errors_total,
            self.db_lock_acquisitions_total,
            self.token_requests_total,
            self.webhook_verifications_total,
            self.replay_attacks_total,
            self.unauthorized_access_total,
            self.egress_gate_closures_total,
            self.egress_sends_rejected_total,
            self.egress_send_cancellations_total,
            self.egress_send_timeouts_total,
            self.egress_cleanup_timeouts_total,
            self.text_turns_total,
            self.text_recovery_outcomes_total,
            self.text_cleanup_failures_total,
            self.maintenance_cycles_total,
            self.maintenance_reconciled_workers_total,
            self.maintenance_recovered_sessions_total,
            self.maintenance_recovered_executions_total,
        ]:
            lines.append(f"# HELP {counter.name} {counter.help_text}")
            lines.append(f"# TYPE {counter.name} counter")
            with counter._lock:
                for labels, val in counter.values.items():
                    lines.append(f"{counter.name}{format_labels(labels)} {val}")

        # Gauges
        for gauge in [
            self.active_sessions,
            self.db_pool_active_connections,
            self.db_pool_idle_connections,
            self.db_pool_requests_waiting,
            self.audio_buffer_depth_frames,
        ]:
            lines.append(f"# HELP {gauge.name} {gauge.help_text}")
            lines.append(f"# TYPE {gauge.name} gauge")
            with gauge._lock:
                for labels, val in gauge.values.items():
                    lines.append(f"{gauge.name}{format_labels(labels)} {val}")

        # Histograms
        for histo in [
            self.session_duration_seconds,
            self.db_op_duration_seconds,
            self.audio_frame_duration_seconds,
            self.barge_in_latency_seconds,
            self.egress_in_flight_at_shutdown,
            self.egress_drain_duration_seconds,
            self.text_turn_duration_seconds,
            self.text_lock_wait_duration_seconds,
            self.text_model_duration_seconds,
            self.text_tool_duration_seconds,
            self.maintenance_cycle_duration_seconds,
        ]:
            lines.append(f"# HELP {histo.name} {histo.help_text}")
            lines.append(f"# TYPE {histo.name} histogram")
            with histo._lock:
                for labels, bucket_counts in histo.counts.items():
                    lbl_dict = dict(labels)
                    cumulative = 0
                    for b in histo.buckets:
                        cumulative += bucket_counts.get(b, 0)
                        lbl_b = {**lbl_dict, "le": str(b)}
                        formatted = format_labels(tuple(sorted(lbl_b.items())))
                        lines.append(f"{histo.name}_bucket{formatted} {cumulative}")
                    # +Inf bucket
                    lbl_inf = {**lbl_dict, "le": "+Inf"}
                    lines.append(f"{histo.name}_bucket{format_labels(tuple(sorted(lbl_inf.items())))} {histo.total_counts[labels]}")
                    lines.append(f"{histo.name}_sum{format_labels(labels)} {histo.sums[labels]}")
                    lines.append(f"{histo.name}_count{format_labels(labels)} {histo.total_counts[labels]}")

        return "\n".join(lines) + "\n"


# Global singleton metrics registry
GLOBAL_METRICS = NexusMetricsRegistry()


@dataclass
class SpanContext:
    trace_id: str
    span_id: str
    parent_span_id: Optional[str] = None
    sampled: bool = True

    def to_w3c_header(self) -> str:
        flags = "01" if self.sampled else "00"
        return f"00-{self.trace_id}-{self.span_id}-{flags}"

    @classmethod
    def from_w3c_header(cls, header: Optional[str]) -> Optional["SpanContext"]:
        if not header:
            return None
        parts = header.strip().split("-")
        if len(parts) == 4 and parts[0] == "00":
            return cls(trace_id=parts[1], span_id=parts[2], sampled=(parts[3] == "01"))
        return None


class TelemetrySpan:
    """Lightweight OpenTelemetry-compatible span with strict PII and secret sanitization."""

    def __init__(self, name: str, parent: Optional[SpanContext] = None):
        self.name = name
        self.trace_id = parent.trace_id if parent else hashlib.sha256(f"{time.time_ns()}".encode()).hexdigest()[:32]
        self.span_id = hashlib.sha256(f"{self.trace_id}{time.time_ns()}".encode()).hexdigest()[:16]
        self.parent_span_id = parent.span_id if parent else None
        self.start_time = time.time()
        self.end_time: Optional[float] = None
        self.attributes: Dict[str, Any] = {}
        self.events: List[Dict[str, Any]] = []
        self.status = "OK"
        self.status_description = ""

    def set_attribute(self, key: str, value: Any) -> None:
        # Enforce strict PII & secret redaction (credentials, DSNs, URIs, reasoning_details)
        self.attributes[key] = sanitize_telemetry_value(key, value)

    def add_event(self, name: str, attributes: Optional[Dict[str, Any]] = None) -> None:
        sanitized = {}
        if attributes:
            for k, v in attributes.items():
                sanitized[k] = sanitize_telemetry_value(str(k), v)
        self.events.append({
            "name": name,
            "timestamp": time.time(),
            "attributes": sanitized,
        })

    def record_exception(self, exception: Exception) -> None:
        self.status = "ERROR"
        safe_msg = scrub_sensitive_string(str(exception))
        self.status_description = safe_msg
        self.add_event("exception", {
            "exception.type": type(exception).__name__,
            "exception.message": safe_msg,
        })

    def finish(self) -> None:
        self.end_time = time.time()

    @property
    def duration_ms(self) -> float:
        end = self.end_time or time.time()
        return (end - self.start_time) * 1000.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "duration_ms": round(self.duration_ms, 2),
            "status": self.status,
            "status_description": self.status_description,
            "attributes": self.attributes,
            "events": self.events,
        }

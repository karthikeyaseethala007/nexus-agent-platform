"""Tests for Phase 2D Observability, Prometheus Metrics Exporter, and Telemetry Spans."""

from __future__ import annotations

import time
import pytest

from src.core.observability import (
    GLOBAL_METRICS,
    NexusMetricsRegistry,
    SpanContext,
    TelemetrySpan,
    hash_pii,
    mask_phone_number,
    sanitize_tenant_id,
)


def test_sanitize_tenant_id():
    assert sanitize_tenant_id("tenant_123") == "tenant_123"
    assert sanitize_tenant_id("client-prod_a") == "client-prod_a"
    assert sanitize_tenant_id("") == "unknown_or_invalid"
    assert sanitize_tenant_id("tenant with spaces") == "unknown_or_invalid"
    assert sanitize_tenant_id("tenant; DROP TABLE users;--") == "unknown_or_invalid"


def test_mask_phone_number():
    assert mask_phone_number("+15551234567") == "+1555****4567"
    assert mask_phone_number("+919876543210") == "+9198****3210"
    assert mask_phone_number("") == "[EMPTY]"
    assert mask_phone_number("123") == "****"


def test_hash_pii():
    h1 = hash_pii("Sensitive Customer SSN")
    h2 = hash_pii("Sensitive Customer SSN")
    h3 = hash_pii("Different Text")
    assert h1 == h2
    assert h1 != h3
    assert len(h1) == 16


def test_metrics_registry_and_prometheus_export():
    registry = NexusMetricsRegistry()

    # Application metrics
    registry.sessions_total.inc(tenant_id="tenant_a", status="started", carrier="twilio")
    registry.active_sessions.set(5.0, tenant_id="tenant_a")
    registry.session_duration_seconds.observe(45.2, tenant_id="tenant_a")
    registry.errors_total.inc(tenant_id="tenant_a", error_type="carrier_timeout")

    # DB metrics
    registry.db_op_duration_seconds.observe(0.015, tenant_id="tenant_a", operation="acquire_lock")
    registry.update_pool_stats({"pool_size": 10, "pool_available": 7, "requests_waiting": 1})
    registry.db_lock_acquisitions_total.inc(tenant_id="tenant_a", result="granted")

    # Media metrics
    registry.audio_frame_duration_seconds.observe(0.0025, operation="resample_bandlimited")
    registry.barge_in_latency_seconds.observe(0.045)
    registry.audio_buffer_depth_frames.set(3.0)

    # Security metrics
    registry.token_requests_total.inc(result="issued")
    registry.webhook_verifications_total.inc(carrier="twilio", result="valid")
    registry.replay_attacks_total.inc(carrier="twilio")
    registry.unauthorized_access_total.inc(tenant_id="tenant_b", violation_type="jwt_expired")

    exported = registry.export_prometheus_text()
    assert "# TYPE nexus_voice_sessions_total counter" in exported
    assert 'nexus_voice_sessions_total{carrier="twilio",status="started",tenant_id="tenant_a"} 1.0' in exported
    assert 'nexus_telephony_pool_connections_active 3.0' in exported
    assert 'nexus_telephony_pool_connections_idle 7.0' in exported
    assert 'nexus_telephony_pool_requests_waiting 1.0' in exported
    assert 'nexus_media_audio_frame_duration_seconds_bucket' in exported
    assert 'nexus_security_replay_attacks_total{carrier="twilio"} 1.0' in exported


def test_telemetry_span_and_w3c_context():
    # Context extraction and generation
    span_ctx = SpanContext(trace_id="4bf92f3577b34da6a3ce929d0e0e4736", span_id="00f067aa0ba902b7", sampled=True)
    header = span_ctx.to_w3c_header()
    assert header == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    parsed = SpanContext.from_w3c_header(header)
    assert parsed is not None
    assert parsed.trace_id == span_ctx.trace_id
    assert parsed.span_id == span_ctx.span_id
    assert parsed.sampled is True

    # Span execution with automatic PII and secret protection
    span = TelemetrySpan("telephony.dispatch", parent=parsed)
    span.set_attribute("tenant_id", "tenant_prod_1")
    span.set_attribute("recipient_phone", "+15551234567")
    span.set_attribute("api_secret_token", "secret_auth_token_xyz")
    span.set_attribute("user_transcript", "My account password is password123")

    span.add_event("call_connected", {"caller_phone": "+18005550199", "carrier": "twilio"})
    span.record_exception(RuntimeError("Temporary carrier 503 Service Unavailable"))
    span.finish()

    data = span.to_dict()
    assert data["name"] == "telephony.dispatch"
    assert data["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert data["status"] == "ERROR"
    assert data["status_description"] == "Temporary carrier 503 Service Unavailable"

    # Verify PII masking
    assert data["attributes"]["recipient_phone"] == "+1555****4567"
    assert data["attributes"]["api_secret_token"] == "[REDACTED_CREDENTIAL]"
    assert "password123" not in data["attributes"]["user_transcript"]
    assert len(data["attributes"]["user_transcript"]) == 16
    assert data["events"][0]["attributes"]["caller_phone"] == "+1800****0199"

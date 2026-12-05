"""Comprehensive regression tests verifying the security remediations across all 5 priorities.

Priorities verified:
1. PII leakage elimination across events, history, partial transcripts, and error paths.
2. Telephony idempotency, ambiguous timeout reconciliation, and webhook replay protection.
3. Spaced and unspaced Aadhaar detection with Verhoeff validation and negative tests.
4. Toll-fraud policies (888 unblocked) and recipient timezone resolution (fail-closed).
5. Strict MCP JSON Schema argument validation (types, required, enum, bounds, additionalProperties).
"""

import asyncio
from datetime import datetime, timezone
import time
import zoneinfo
import pytest

from src.core.events import VoiceEventType
from src.core.security import DestinationPolicy, VoiceSecurityValidator
from src.core.session import ConversationState, VoiceSession
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.circuit_breaker import (
    CarrierCircuitBreaker,
    DispatchStatus,
    OutboundCallRequest,
    TelephonyIdempotencyManager,
)
from src.tools.mcp_bridge import MCPToolBridge


# ==============================================================================
# PRIORITY 1: CRITICAL PII LEAKAGE REGRESSION TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_regression_raw_transcript_never_leaked_in_event_bus():
    """Verify that neither TRANSCRIPT_FINAL nor TRANSCRIPT_PARTIAL leak unredacted raw_text."""
    emitted_events = []

    def on_event(event):
        emitted_events.append(event)

    stt = MockSTT()
    tts = MockTTS()
    session = VoiceSession(
        session_id="test-remediation-pii-leak",
        tenant_id="tenant-1",
        agent_id="agent-1",
        stt=stt,
        tts=tts,
        disclosure_message="",
        on_event=on_event,
    )

    await session.start()

    # Valid dummy card (Stripe test Visa: 4242...) + SSN + Email + Valid Aadhaar (2345 6789 0124)
    sensitive_user_speech = (
        "My Visa card is 4242 4242 4242 4242, SSN is 987-65-4321, "
        "Aadhaar is 2345 6789 0124, and email is user@nexus.internal"
    )

    # 1. Feed audio / speech turn
    stt.inject_transcript(sensitive_user_speech, is_final=True, end_of_turn=True)
    await session.handle_user_speech_start()
    await session.handle_user_speech_stop()

    # Wait for STT consumer task to process
    await asyncio.sleep(0.1)

    # Check all emitted events
    for event in emitted_events:
        payload_str = str(event.payload)
        # Verify raw credentials are NOT present in any event payload
        assert "4242 4242 4242 4242" not in payload_str
        assert "4242424242424242" not in payload_str
        assert "987-65-4321" not in payload_str
        assert "2345 6789 0124" not in payload_str
        assert "user@nexus.internal" not in payload_str
        assert "raw_text" not in event.payload

    # Check conversation history stored in memory
    for msg in session.history:
        assert "4242 4242 4242 4242" not in msg["content"]
        assert "987-65-4321" not in msg["content"]
        assert "2345 6789 0124" not in msg["content"]
        assert "user@nexus.internal" not in msg["content"]

    await session.terminate()


@pytest.mark.asyncio
async def test_regression_interim_partial_transcripts_are_redacted():
    """Verify that interim / streaming partial transcripts are also sanitized before emission."""
    emitted_partials = []

    def on_event(event):
        if event.event_type == VoiceEventType.TRANSCRIPT_PARTIAL:
            emitted_partials.append(event)

    stt = MockSTT()
    tts = MockTTS()
    session = VoiceSession(
        session_id="test-partial-redaction",
        tenant_id="tenant-1",
        agent_id="agent-1",
        stt=stt,
        tts=tts,
        disclosure_message="",
        on_event=on_event,
    )
    await session.start()

    # Inject interim partial result
    stt.inject_transcript("Card is 4242424242424242 and email is alice@nexus.ai", is_final=False, end_of_turn=False)
    await asyncio.sleep(0.05)

    assert len(emitted_partials) >= 1
    partial_payload = emitted_partials[0].payload
    assert "4242424242424242" not in partial_payload["text"]
    assert "alice@nexus.ai" not in partial_payload["text"]
    assert "[REDACTED_PAYMENT_CARD]" in partial_payload["text"]
    assert "[REDACTED_EMAIL]" in partial_payload["text"]

    await session.terminate()


# ==============================================================================
# PRIORITY 2: TELEPHONY IDEMPOTENCY & REPLAY PROTECTION TESTS
# ==============================================================================

def test_telephony_idempotency_prevents_duplicate_dispatch():
    """Verify that identical idempotency keys or simultaneous calls to the same number are blocked."""
    manager = TelephonyIdempotencyManager()

    req1 = OutboundCallRequest(
        idempotency_key="idemp-key-001",
        tenant_id="tenant-a",
        agent_id="agent-1",
        from_number="+18005550100",
        to_number="+14155550199",
    )

    # 1. First dispatch attempt -> Accepted
    ok, err, record = manager.register_dispatch_attempt(req1, carrier="exotel")
    assert ok is True
    assert err is None
    assert record.status == DispatchStatus.PENDING

    # 2. Duplicate dispatch attempt with same idempotency key -> Blocked
    ok_dup, err_dup, _ = manager.register_dispatch_attempt(req1, carrier="exotel")
    assert ok_dup is False
    assert "DUPLICATE_IDEMPOTENCY_KEY" in err_dup

    # 3. Different key but same recipient number while call is pending -> Blocked (prevents simultaneous ring)
    req2 = OutboundCallRequest(
        idempotency_key="idemp-key-002",
        tenant_id="tenant-a",
        agent_id="agent-1",
        from_number="+18005550100",
        to_number="+14155550199",
    )
    ok_sim, err_sim, _ = manager.register_dispatch_attempt(req2, carrier="twilio")
    assert ok_sim is False
    assert "ACTIVE_CALL_IN_FLIGHT" in err_sim


def test_ambiguous_timeout_blocks_automatic_fallback_without_reconciliation():
    """Verify that an ambiguous carrier timeout halts fallback until carrier state is reconciled."""
    manager = TelephonyIdempotencyManager()
    breaker = CarrierCircuitBreaker(idempotency_manager=manager)

    req = OutboundCallRequest(
        idempotency_key="idemp-key-timeout-01",
        tenant_id="tenant-a",
        agent_id="agent-1",
        from_number="+18005550100",
        to_number="+14155550122",
    )

    # Register dispatch to Exotel
    manager.register_dispatch_attempt(req, carrier="exotel")

    # Simulate ambiguous network timeout (e.g. 504 Gateway Timeout or Socket Timeout)
    manager.record_dispatch_result(
        idempotency_key=req.idempotency_key,
        is_definitive_success=False,
        is_ambiguous_timeout=True,
        error_message="HTTP 504 Gateway Timeout",
    )

    # Automatic fallback should be BLOCKED because carrier switch may have received dial request!
    can_fallback, reason = breaker.can_fallback_after_failure("exotel", is_ambiguous_timeout=True)
    assert can_fallback is False
    assert "CANNOT_FALLBACK_ON_AMBIGUOUS_TIMEOUT" in reason
    assert "Reconciliation required" in reason

    # Attempting to re-dispatch with another carrier is blocked
    ok, err, _ = manager.register_dispatch_attempt(req, carrier="twilio")
    assert ok is False
    assert "RECONCILIATION_REQUIRED" in err

    # Perform active reconciliation: query carrier API and discover carrier never established call
    reconciled, notes = manager.reconcile_ambiguous_call(
        idempotency_key=req.idempotency_key,
        confirmed_carrier_status="failed",
    )
    assert reconciled is True
    assert "never established" in notes

    # Now that reconciliation verified leg failed, safe to retry or dispatch fallback!
    req_retry = OutboundCallRequest(
        idempotency_key="idemp-key-timeout-01-retry",
        tenant_id="tenant-a",
        agent_id="agent-1",
        from_number="+18005550100",
        to_number="+14155550122",
    )
    ok_after, err_after, _ = manager.register_dispatch_attempt(req_retry, carrier="twilio")
    assert ok_after is True


def test_webhook_timestamp_window_and_replay_protection():
    """Verify rejection of expired timestamps and replayed webhook signatures."""
    sig = "fake-valid-test-signature-12345"
    now = time.time()

    # 1. Fresh webhook within window -> Accepted
    ok, err = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier=sig, timestamp=now - 10.0, max_drift_seconds=300.0
    )
    assert ok is True
    assert err is None

    # 2. Replay attack: identical signature submitted again within TTL window -> Rejected
    ok_replay, err_replay = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier=sig, timestamp=now - 5.0, max_drift_seconds=300.0
    )
    assert ok_replay is False
    assert "REPLAY_ATTACK_DETECTED" in err_replay

    # 3. Expired webhook: timestamp 10 minutes (600s) old -> Rejected
    ok_expired, err_expired = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier="new-unique-sig-999", timestamp=now - 600.0, max_drift_seconds=300.0
    )
    assert ok_expired is False
    assert "WEBHOOK_TIMESTAMP_EXPIRED" in err_expired


# ==============================================================================
# PRIORITY 3: AADHAAR & VERHOEFF DETECTION TESTS
# ==============================================================================

def test_aadhaar_positive_spaced_and_unspaced_verhoeff():
    """Verify that both spaced and unspaced 12-digit Aadhaar values passing Verhoeff are redacted."""
    # Generate valid test Aadhaar strings
    # Base 1: 2345 6789 012 -> check digit is 4 -> '2345 6789 0124'
    valid_spaced = "My Aadhaar is 2345 6789 0124 please verify."
    redacted_sp, items_sp = VoiceSecurityValidator.redact_pii(valid_spaced)
    assert "[REDACTED_AADHAAR]" in redacted_sp
    assert "2345 6789 0124" not in redacted_sp
    assert "INDIAN_AADHAAR" in items_sp

    # Base 2: 98765432109 -> check digit is 6 -> '987654321096' (unspaced)
    valid_unspaced = "Aadhaar number: 987654321096 on file."
    redacted_unsp, items_unsp = VoiceSecurityValidator.redact_pii(valid_unspaced)
    assert "[REDACTED_AADHAAR]" in redacted_unsp
    assert "987654321096" not in redacted_unsp
    assert "INDIAN_AADHAAR" in items_unsp


def test_aadhaar_negative_cases_arbitrary_12_digits_not_redacted():
    """Verify that arbitrary 12-digit numbers failing Verhoeff or starting with 0/1 are NOT redacted as Aadhaar."""
    # Arbitrary 12-digit order number (fails Verhoeff)
    order_num = "Your shipment tracking number is 1234 5678 9012."
    redacted, items = VoiceSecurityValidator.redact_pii(order_num)
    assert "INDIAN_AADHAAR" not in items
    assert "1234 5678 9012" in redacted

    # Unspaced 12-digit inventory SKU that fails Verhoeff
    sku_num = "Product SKU 987654321090 is in stock."
    redacted_sku, items_sku = VoiceSecurityValidator.redact_pii(sku_num)
    assert "INDIAN_AADHAAR" not in items_sku
    assert "987654321090" in redacted_sku


# ==============================================================================
# PRIORITY 4: TOLL-FRAUD & CALLING-HOURS TIMEZONE RESOLUTION TESTS
# ==============================================================================

def test_toll_free_888_is_allowed_and_fraud_blocked():
    """Verify 888 toll-free numbers are allowed, while 900, 976, and satellite fraud numbers are blocked."""
    policy = DestinationPolicy()

    # 1. North American Toll-Free (888, 800) -> Allowed
    ok_888, _ = VoiceSecurityValidator.validate_outbound_destination("+18885550199", policy.blocked_patterns)
    assert ok_888 is True

    ok_800, _ = VoiceSecurityValidator.validate_outbound_destination("+18005550199", policy.blocked_patterns)
    assert ok_800 is True

    # 2. Premium 1-900 / 1-976 -> Blocked
    ok_900, err_900 = VoiceSecurityValidator.validate_outbound_destination("+19005550100", policy.blocked_patterns)
    assert ok_900 is False
    assert "900" in err_900

    ok_976, err_976 = VoiceSecurityValidator.validate_outbound_destination("+19765550100", policy.blocked_patterns)
    assert ok_976 is False
    assert "976" in err_976

    # 3. Satellite / IRSF destinations (+881, +53) -> Blocked
    ok_sat, err_sat = VoiceSecurityValidator.validate_outbound_destination("+88165551234", policy.blocked_patterns)
    assert ok_sat is False


def test_calling_hours_timezone_resolution_and_fail_closed():
    """Verify timezone resolution from area codes and fail-closed policy on unknown destinations."""
    # 1. India (+91) resolves to Asia/Kolkata
    tz_in = VoiceSecurityValidator.resolve_recipient_timezone("+919876543210")
    assert tz_in.key == "Asia/Kolkata"

    # 2. US Pacific (415) resolves to America/Los_Angeles
    tz_sf = VoiceSecurityValidator.resolve_recipient_timezone("+14155550123")
    assert tz_sf.key == "America/Los_Angeles"

    # 3. US Eastern (212) resolves to America/New_York
    tz_ny = VoiceSecurityValidator.resolve_recipient_timezone("+12125550144")
    assert tz_ny.key == "America/New_York"

    # 4. Unknown destination -> Fail closed (returns None, outbound blocked)
    tz_unknown = VoiceSecurityValidator.resolve_recipient_timezone("+999999999999")
    assert tz_unknown is None

    allowed, err, _ = VoiceSecurityValidator.validate_calling_hours_for_destination("+999999999999")
    assert allowed is False
    assert "CANNOT_RESOLVE_RECIPIENT_TIMEZONE" in err


def test_calling_hours_deterministic_timezone_evaluation():
    """Test calling hours validation using deterministic reference datetime across timezones."""
    # Reference: 18:00 UTC (6 PM UTC)
    # In New York (EDT, UTC-4): 14:00 (2 PM) -> WITHIN 09:00 - 21:00 window -> Allowed
    # In Kolkata (IST, UTC+5:30): 23:30 (11:30 PM) -> OUTSIDE 09:00 - 21:00 window -> Blocked
    ref_utc = datetime(2026, 7, 15, 18, 0, 0, tzinfo=timezone.utc)

    # US New York call (212) at 18:00 UTC (14:00 EDT)
    allowed_ny, err_ny, tz_ny = VoiceSecurityValidator.validate_calling_hours_for_destination(
        phone_number="+12125550144", reference_dt=ref_utc
    )
    assert allowed_ny is True
    assert tz_ny == "America/New_York"

    # India call (+91) at 18:00 UTC (23:30 IST)
    allowed_in, err_in, tz_in = VoiceSecurityValidator.validate_calling_hours_for_destination(
        phone_number="+919876543210", reference_dt=ref_utc
    )
    assert allowed_in is False
    assert "OUTSIDE_PERMISSIBLE_CALLING_HOURS" in err_in
    assert tz_in == "Asia/Kolkata"


# ==============================================================================
# PRIORITY 5: MCP JSON SCHEMA ARGUMENT VALIDATION TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_mcp_schema_validation_type_mismatch_rejected():
    """Verify that arguments with type mismatches are rejected before execution."""
    bridge = MCPToolBridge(enabled_tools=["get_store_hours", "process_refund"])

    # 1. day_of_week must be string; integer is passed -> Rejected
    result = await bridge.execute_tool(
        tool_name="get_store_hours",
        arguments={"day_of_week": 12345},
        tenant_id="tenant-1",
        agent_id="agent-1",
    )
    assert result["status"] == "error"
    assert result["error_code"] == "INVALID_TOOL_ARGUMENTS"
    assert "must be a string" in result["message"]

    # 2. amount must be number; string is passed -> Rejected
    result_refund = await bridge.execute_tool(
        tool_name="process_refund",
        arguments={"order_id": "ORD-123", "amount": "one hundred"},
        tenant_id="tenant-1",
        agent_id="agent-1",
        user_confirmed=True,
        out_of_band_verified=True,
    )
    assert result_refund["status"] == "error"
    assert result_refund["error_code"] == "INVALID_TOOL_ARGUMENTS"
    assert "must be a number" in result_refund["message"]


@pytest.mark.asyncio
async def test_mcp_schema_validation_disallowed_properties_rejected():
    """Verify that unexpected extra arguments are rejected (additionalProperties: False)."""
    bridge = MCPToolBridge(enabled_tools=["get_store_hours"])

    result = await bridge.execute_tool(
        tool_name="get_store_hours",
        arguments={
            "day_of_week": "monday",
            "malicious_sql_injection": "DROP TABLE users; --",
        },
        tenant_id="tenant-1",
        agent_id="agent-1",
    )
    assert result["status"] == "error"
    assert result["error_code"] == "INVALID_TOOL_ARGUMENTS"
    assert "Disallowed additional property" in result["message"]


@pytest.mark.asyncio
async def test_mcp_schema_validation_range_and_pattern_constraints():
    """Verify numeric bounds (minimum/maximum) and string regex pattern constraints."""
    bridge = MCPToolBridge(enabled_tools=["process_refund", "check_appointment"])

    # 1. Refund amount below minimum (0.00) -> Rejected
    res_zero = await bridge.execute_tool(
        tool_name="process_refund",
        arguments={"order_id": "ORD-123", "amount": 0.0},
        tenant_id="tenant-1",
        agent_id="agent-1",
        user_confirmed=True,
        out_of_band_verified=True,
    )
    assert res_zero["status"] == "error"
    assert "below minimum" in res_zero["message"]

    # 2. Refund amount above maximum (> 5000) -> Rejected
    res_max = await bridge.execute_tool(
        tool_name="process_refund",
        arguments={"order_id": "ORD-123", "amount": 10000.0},
        tenant_id="tenant-1",
        agent_id="agent-1",
        user_confirmed=True,
        out_of_band_verified=True,
    )
    assert res_max["status"] == "error"
    assert "exceeds maximum" in res_max["message"]

    # 3. Appointment ID format violation (does not match ^APPT-[0-9]{3,6}$) -> Rejected
    res_appt = await bridge.execute_tool(
        tool_name="check_appointment",
        arguments={"appointment_id": "INVALID-ID"},
        tenant_id="tenant-1",
        agent_id="agent-1",
    )
    assert res_appt["status"] == "error"
    assert "does not match pattern" in res_appt["message"]

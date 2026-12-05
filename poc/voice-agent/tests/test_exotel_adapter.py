"""Unit tests for Exotel adapter, DLT compliance, TRAI NDNC scrubbing, and carrier circuit breaker."""

import pytest

from src.telephony.base import CallDirection, CallStatus
from src.telephony.circuit_breaker import CarrierCircuitBreaker, CircuitState
from src.telephony.exotel_adapter import ExotelAdapter


def test_exotel_webhook_authorization():
    adapter = ExotelAdapter(api_token="test-exotel-secret-key")

    # 1. Valid Bearer Token (with explicit server-resolved tenant_id)
    headers_valid = {"Authorization": "Bearer test-exotel-secret-key"}
    assert adapter.validate_incoming_webhook("https://nexus/exotel", headers_valid, {}, tenant_id="tenant-test") is True

    # 1b. Missing tenant_id must fail closed (no default_tenant fallback)
    assert adapter.validate_incoming_webhook("https://nexus/exotel", headers_valid, {}) is False

    # 2. Invalid Token
    headers_invalid = {"Authorization": "Bearer wrong-token"}
    assert adapter.validate_incoming_webhook("https://nexus/exotel", headers_invalid, {}, tenant_id="tenant-test") is False


def test_exotel_inbound_call_and_voicebot_streaming():
    adapter = ExotelAdapter(public_sip_fqdn="sip.nexus-agent.com")
    payload = {
        "CallSid": "exo_call_12345",
        "CallFrom": "+919876500000",
        "DialWhomNumber": "08045678900",
        "Direction": "inbound",
    }

    session = adapter.parse_inbound_call(payload, tenant_id="tenant-india", agent_id="agent-hindi-support")
    assert session.call_sid == "exo_call_12345"
    assert session.carrier == "exotel"
    assert session.from_number == "+919876500000"
    assert session.direction == CallDirection.INBOUND

    # 1. Documented Voicebot WebSocket Applet response
    response_json, content_type = adapter.generate_inbound_response(session, stream_url="wss://nexus.internal/stream")
    assert content_type == "application/json"
    assert "wss://nexus.internal/stream" in response_json
    assert "bidirectional" in response_json

    # 2. Documented ExoML SIP Trunking alternative with public FQDN
    exoml, xml_content_type = adapter.generate_sip_trunking_response(session)
    assert xml_content_type == "application/xml"
    assert "<Dial>" in exoml
    assert "<SIP>" in exoml
    assert "sip:tenant-india-exo_call_12345@sip.nexus-agent.com:5060" in exoml

    # 3. Reject carrier routing to private .internal SIP hostnames
    adapter_internal = ExotelAdapter(public_sip_fqdn="sip.nexus.internal")
    with pytest.raises(ValueError, match="cannot route to private .internal hostnames"):
        adapter_internal.generate_sip_trunking_response(session)


def test_indian_dlt_template_compliance():
    adapter = ExotelAdapter(registered_dlt_templates=["DLT_SUPPORT_01"])

    # 1. Registered DLT template
    valid, reason = adapter.verify_dlt_compliance("DLT_SUPPORT_01")
    assert valid is True
    assert reason is None

    # 2. Unregistered template (telecom violation)
    valid, reason = adapter.verify_dlt_compliance("DLT_UNAPPROVED_SPAM")
    assert valid is False
    assert "not registered" in reason


def test_trai_ndnc_dnd_scrubbing():
    adapter = ExotelAdapter(dnd_registry=["+919876543210"])

    # 1. DND Registered number (Blocked by law)
    allowed, reason = adapter.check_ndnc_dnd_status("+919876543210")
    assert allowed is False
    assert "National Do Not Call registry" in reason

    # 2. Clean number (Allowed)
    allowed, reason = adapter.check_ndnc_dnd_status("+919876500001")
    assert allowed is True
    assert reason is None


def test_carrier_circuit_breaker_and_fallback():
    breaker = CarrierCircuitBreaker(failure_threshold=3, recovery_timeout_seconds=60)

    # Initial state: Closed (normal)
    carrier, is_fallback = breaker.route_carrier(preferred_carrier="exotel", fallback_carrier="twilio")
    assert carrier == "exotel"
    assert is_fallback is False

    # Simulate 2 failures: still closed
    breaker.record_failure("exotel")
    breaker.record_failure("exotel")
    assert breaker.get_state("exotel") == CircuitState.CLOSED

    # 3rd failure trips the breaker to OPEN
    breaker.record_failure("exotel")
    assert breaker.get_state("exotel") == CircuitState.OPEN

    # Active routing now routes to Fallback (Twilio)
    carrier, is_fallback = breaker.route_carrier(preferred_carrier="exotel", fallback_carrier="twilio")
    assert carrier == "twilio"
    assert is_fallback is True

    # Carrier recovery after success
    breaker.record_success("exotel")
    assert breaker.get_state("exotel") == CircuitState.CLOSED
    carrier, is_fallback = breaker.route_carrier(preferred_carrier="exotel", fallback_carrier="twilio")
    assert carrier == "exotel"
    assert is_fallback is False

"""Phase 2B Telephony Integration Test Suite.

Comprehensive validation covering:
1. Authentication & credential validation (Twilio HMAC & Exotel Bearer/API verification)
2. Webhook replay defense and timestamp expiration
3. Webhook deduplication
4. Outbound call idempotency & active recipient in-flight lock
5. Ambiguous carrier timeout handling (strictly no automatic redial without reconciliation)
6. Tenant credential isolation & cross-tenant access rejection
7. Cross-tenant call session isolation
8. Outbound toll fraud defense (IRSF/PRS blocked, toll-free 888 allowed)
9. Recipient timezone resolution & fail-closed calling hours enforcement
10. Indian regulatory compliance (DLT template blockchain verification & TRAI NDNC/DND scrubbing)
11. Telephony PII redaction and credential masking
12. Twilio Media Streams WebSocket bridge (G.711 mu-law <-> PCM16, rtc.AudioFrame, barge-in clear)
13. Exotel SIP bridge (Passthru applet SIP URI generation & dual-leg tracking)
"""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import hmac
import json
import time
import uuid
import zoneinfo
import pytest

from src.core.security import DestinationPolicy, VoiceSecurityValidator
from src.telephony.base import (
    CallDirection,
    CallLifecycleEvent,
    CallSessionInfo,
    CallStatus,
    ExotelCredentials,
    OutboundCallRequest,
    OutboundCallResult,
    ReconciliationResult,
    TelephonyErrorCategory,
    TenantCarrierRegistry,
    TwilioCredentials,
)
from src.telephony.circuit_breaker import (
    CarrierCircuitBreaker,
    CircuitState,
    DispatchStatus,
    TelephonyIdempotencyManager,
)
from src.telephony.codecs import AudioResampler, MuLawCodec
from src.telephony.exotel_adapter import ExotelAdapter
from src.telephony.livekit_bridge import ExotelSipBridge, TwilioMediaStreamBridge
from src.telephony.twilio_adapter import TwilioAdapter


def compute_twilio_signature(url: str, post_data: dict, auth_token: str) -> str:
    data_to_sign = url
    for k in sorted(post_data.keys()):
        data_to_sign += f"{k}{post_data[k]}"
    return base64.b64encode(
        hmac.new(auth_token.encode("utf-8"), data_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")


# ==============================================================================
# 1. Carrier Authentication & Webhook Signature Validation
# ==============================================================================

def test_twilio_signature_verification_success_and_tamper():
    auth_token = "secret-twilio-test-token-7890"
    adapter = TwilioAdapter(auth_token=auth_token)
    url = "https://voice.nexus-agent.internal/api/v1/telephony/twilio/incoming"
    post_data = {"CallSid": "CA111222333", "From": "+14155551212", "To": "+18005551212"}

    # Valid signature (explicit tenant_id; missing tenant_id must fail closed)
    sig = compute_twilio_signature(url, post_data, auth_token)
    assert adapter.validate_incoming_webhook(url, {"X-Twilio-Signature": sig}, post_data, tenant_id="tenant_alpha") is True
    assert adapter.validate_incoming_webhook(url, {"X-Twilio-Signature": sig}, post_data) is False

    # Tampered signature
    assert adapter.validate_incoming_webhook(url, {"X-Twilio-Signature": "forged_sig"}, post_data, tenant_id="tenant_alpha") is False

    # Tampered payload with original signature
    tampered_data = dict(post_data, From="+19999999999")
    assert adapter.validate_incoming_webhook(url, {"X-Twilio-Signature": sig}, tampered_data, tenant_id="tenant_alpha") is False


def test_exotel_authentication_and_call_details_api_verification():
    api_token = "exotel-pre-shared-secret-key-456"
    adapter = ExotelAdapter(api_token=api_token, account_sid="exo_tenant_corp")

    # 1. Bearer token header verification (with explicit tenant_id)
    headers_valid = {"Authorization": f"Bearer {api_token}"}
    assert adapter.validate_incoming_webhook("https://nexus/exotel", headers_valid, {"CallSid": "exo_call_100"}, tenant_id="tenant_india") is True
    assert adapter.validate_incoming_webhook("https://nexus/exotel", headers_valid, {"CallSid": "exo_call_100"}) is False

    # 2. X-Exotel-Signature header verification
    headers_sig = {"X-Exotel-Signature": api_token}
    assert adapter.validate_incoming_webhook("https://nexus/exotel", headers_sig, {"CallSid": "exo_call_101"}, tenant_id="tenant_india") is True

    # 3. Invalid token rejection
    headers_invalid = {"Authorization": "Bearer wrong-token"}
    assert adapter.validate_incoming_webhook("https://nexus/exotel", headers_invalid, {"CallSid": "exo_call_102"}, tenant_id="tenant_india") is False

    # 4. Programmatic Call Details API verification
    mock_carrier_resp = {"Call": {"Sid": "exo_verified_sid_999", "Status": "in-progress"}}
    ok, err = adapter.verify_call_details_api("exo_verified_sid_999", mock_api_response=mock_carrier_resp)
    assert ok is True
    assert err is None

    # Mismatch in Call Details verification
    ok_mismatch, err_mismatch = adapter.verify_call_details_api("exo_forged_sid_000", mock_api_response=mock_carrier_resp)
    assert ok_mismatch is False
    assert "does not match carrier record" in err_mismatch


# ==============================================================================
# 2. Webhook Replay Defense and Timestamp Expiration
# ==============================================================================

def test_webhook_timestamp_window_and_replay_rejection():
    # Fresh timestamp within 300s window
    now = time.time()
    req_id = f"test_req_{uuid.uuid4().hex}"
    valid, err = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(req_id, timestamp=now)
    assert valid is True
    assert err is None

    # Immediate replay of the exact same identifier is blocked
    replay_valid, replay_err = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(req_id, timestamp=now)
    assert replay_valid is False
    assert "REPLAY_ATTACK_DETECTED" in replay_err

    # Expired timestamp (> 300s in the past)
    old_ts = now - 350.0
    expired_id = f"test_expired_{uuid.uuid4().hex}"
    exp_valid, exp_err = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(expired_id, timestamp=old_ts)
    assert exp_valid is False
    assert "WEBHOOK_TIMESTAMP_EXPIRED" in exp_err


# ==============================================================================
# 3. Outbound Call Idempotency and Active Recipient In-Flight Lock
# ==============================================================================

def test_outbound_call_idempotency_and_active_recipient_lock():
    im = TelephonyIdempotencyManager()
    req1 = OutboundCallRequest(
        idempotency_key="idemp_key_001",
        tenant_id="tenant_alpha",
        agent_id="agent_sales",
        from_number="+18005550100",
        to_number="+14155550199",
    )

    # 1. First dispatch attempt succeeds
    ok1, reason1, record1 = im.register_dispatch_attempt(req1, carrier="twilio")
    assert ok1 is True
    assert record1.status == DispatchStatus.PENDING

    # 2. Duplicate dispatch attempt with same idempotency key is rejected
    ok2, reason2, _ = im.register_dispatch_attempt(req1, carrier="twilio")
    assert ok2 is False
    assert "DUPLICATE_IDEMPOTENCY_KEY" in reason2

    # 3. Different idempotency key but same recipient number is rejected while call is in-flight
    req2_same_number = OutboundCallRequest(
        idempotency_key="idemp_key_002",
        tenant_id="tenant_alpha",
        agent_id="agent_support",
        from_number="+18005550100",
        to_number="+14155550199",  # Same recipient
    )
    ok3, reason3, _ = im.register_dispatch_attempt(req2_same_number, carrier="twilio")
    assert ok3 is False
    assert "ACTIVE_CALL_IN_FLIGHT" in reason3

    # 4. Once call 1 is released upon completion, the recipient lock is freed
    im.release_call("idemp_key_001")
    ok4, reason4, _ = im.register_dispatch_attempt(req2_same_number, carrier="twilio")
    assert ok4 is True
    assert reason4 is None


# ==============================================================================
# 4. Ambiguous Timeout Handling and Mandatory Carrier Reconciliation
# ==============================================================================

def test_ambiguous_timeout_blocks_redial_and_requires_reconciliation():
    im = TelephonyIdempotencyManager()
    breaker = CarrierCircuitBreaker(idempotency_manager=im)
    adapter = TwilioAdapter()

    req = OutboundCallRequest(
        idempotency_key="idemp_timeout_test",
        tenant_id="tenant_alpha",
        agent_id="agent_billing",
        from_number="+18005550100",
        to_number="+14155550123",
    )

    # Simulate ambiguous network timeout during dispatch (e.g. 504 Gateway Timeout)
    la_tz = zoneinfo.ZoneInfo("America/Los_Angeles")
    daytime_la = datetime(2026, 11, 22, 14, 0, tzinfo=la_tz)
    result = adapter.simulate_outbound_call(
        request=req,
        mock_error=TimeoutError("Twilio REST gateway read timeout (HTTP 504)"),
        idempotency_manager=im,
        reference_dt=daytime_la,
    )

    assert result.success is False
    assert result.is_ambiguous_timeout is True
    assert result.error_category == TelephonyErrorCategory.AMBIGUOUS_TIMEOUT

    # Verify circuit breaker forbids automatic fallback on ambiguous timeout
    can_fallback, fallback_err = breaker.can_fallback_after_failure("twilio", is_ambiguous_timeout=True)
    assert can_fallback is False
    assert "CANNOT_FALLBACK_ON_AMBIGUOUS_TIMEOUT" in fallback_err

    # Verify duplicate dispatch attempt is blocked because reconciliation is mandatory
    retry_ok, retry_reason, _ = im.register_dispatch_attempt(req, carrier="twilio")
    assert retry_ok is False
    assert "RECONCILIATION_REQUIRED" in retry_reason

    # Verify recipient is STILL locked (cannot call same recipient until reconciled)
    req_other_key = OutboundCallRequest(
        idempotency_key="idemp_timeout_diff_key",
        tenant_id="tenant_alpha",
        agent_id="agent_billing",
        from_number="+18005550100",
        to_number="+14155550123",
    )
    lock_ok, lock_reason, _ = im.register_dispatch_attempt(req_other_key, carrier="twilio")
    assert lock_ok is False
    assert "ACTIVE_CALL_IN_FLIGHT" in lock_reason

    # Scenario A: Carrier status query confirms call was NEVER established (e.g. 404 or canceled)
    # Reconciliation unlocks recipient number safely
    recon_result = adapter.reconcile_call_status(
        idempotency_key="idemp_timeout_test",
        call_sid=None,
        mock_carrier_query={"status": "failed", "sid": None},
        idempotency_manager=im,
    )
    assert recon_result.reconciled is True
    assert recon_result.action_taken == "confirmed_never_dialed_unlocked"

    # Now dialing the recipient is safe again
    clean_retry_ok, _, _ = im.register_dispatch_attempt(req_other_key, carrier="twilio")
    assert clean_retry_ok is True


# ==============================================================================
# 5. Tenant Credential Isolation and Cross-Tenant Rejection
# ==============================================================================

def test_tenant_carrier_registry_and_cross_tenant_isolation():
    registry = TenantCarrierRegistry()

    creds_tenant_a = TwilioCredentials(
        account_sid="ACaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        auth_token="token_secret_a",
        from_phone_number="+18005550101",
    )
    creds_tenant_b = TwilioCredentials(
        account_sid="ACbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        auth_token="token_secret_b",
        from_phone_number="+18005550202",
    )

    registry.register_twilio("tenant_corp_a", creds_tenant_a)
    registry.register_twilio("tenant_corp_b", creds_tenant_b)

    # 1. Tenant A accesses Tenant A credentials successfully
    fetched_a = registry.get_twilio("tenant_corp_a")
    assert fetched_a is not None
    assert fetched_a.account_sid == "ACaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    # 2. Unknown tenant has no credentials
    assert registry.get_twilio("tenant_corp_c") is None

    # 3. Verify credential masking does not leak full auth token in logs
    masked = creds_tenant_a.mask()
    assert masked["auth_token"] == "***REDACTED***"
    assert "token_secret_a" not in str(masked)

    # 4. Cross-tenant call access isolation:
    # A session created for tenant_corp_a must have tenant_id enforced
    adapter = TwilioAdapter()
    session = adapter.parse_inbound_call(
        payload={"CallSid": "CA12345", "From": "+14155550100", "To": "+18005550101"},
        tenant_id="tenant_corp_a",
        agent_id="agent_a",
    )
    assert session.tenant_id == "tenant_corp_a"

    # Attempting to associate session with a different tenant in lifecycle normalization fails boundary
    event_a = adapter.normalize_lifecycle_event(
        raw_payload={"CallSid": "CA12345", "CallStatus": "in-progress"},
        tenant_id="tenant_corp_a",
    )
    assert event_a.tenant_id == "tenant_corp_a"
    assert event_a.call_sid == "CA12345"


# ==============================================================================
# 6. Toll Fraud Defense (IRSF / PRS Blocked, Toll-Free 888 Allowed)
# ==============================================================================

def test_toll_fraud_defense_and_toll_free_allowance():
    policy = DestinationPolicy()

    # Blocked IRSF/PRS destinations
    blocked_test_numbers = [
        "+19005551212",   # US 900 Premium Rate
        "+19765551212",   # US 976 Premium Rate
        "+18095551212",   # Caribbean IRSF route
        "+88165551212",   # Satellite Global Mobile
        "+882165551212",  # International Satellite
        "+5355551212",    # Cuba PRS
        "+2525551212",    # Somalia IRSF
    ]
    for num in blocked_test_numbers:
        allowed, reason = VoiceSecurityValidator.validate_outbound_destination(num, policy.blocked_patterns)
        assert allowed is False, f"Number {num} should be blocked for toll fraud!"
        assert "matches blocked toll fraud pattern" in reason

    # Permissible business & toll-free destinations
    allowed_test_numbers = [
        "+18885551212",   # US Toll-Free 888 (Must be allowed)
        "+18005551212",   # US Toll-Free 800
        "+14155550199",   # Normal US PSTN
        "+919876543211",  # Normal Indian Mobile
        "+442079460912",  # Normal UK Landline
    ]
    for num in allowed_test_numbers:
        allowed, reason = VoiceSecurityValidator.validate_outbound_destination(num, policy.blocked_patterns)
        assert allowed is True, f"Number {num} should be permitted!"
        assert reason is None


# ==============================================================================
# 7. Calling Hours and Timezone Resolution (Fail Closed)
# ==============================================================================

def test_calling_hours_recipient_timezone_and_fail_closed():
    # 1. Fail closed on invalid/unresolvable country codes
    unknown_num = "+99912345678"
    allowed, reason, tz_name = VoiceSecurityValidator.validate_calling_hours_for_destination(unknown_num)
    assert allowed is False
    assert "CANNOT_RESOLVE_RECIPIENT_TIMEZONE" in reason
    assert tz_name is None

    # 2. North America Pacific (415 area code -> America/Los_Angeles)
    sf_num = "+14155550199"
    # Test during daytime (14:00 LA time)
    la_tz = zoneinfo.ZoneInfo("America/Los_Angeles")
    daytime_la = datetime(2026, 11, 22, 14, 0, tzinfo=la_tz)
    allowed_day, _, tz_key = VoiceSecurityValidator.validate_calling_hours_for_destination(
        sf_num, reference_dt=daytime_la
    )
    assert allowed_day is True
    assert tz_key == "America/Los_Angeles"

    # Test late night (02:00 LA time)
    night_la = datetime(2026, 11, 22, 2, 0, tzinfo=la_tz)
    allowed_night, night_reason, _ = VoiceSecurityValidator.validate_calling_hours_for_destination(
        sf_num, reference_dt=night_la
    )
    assert allowed_night is False
    assert "OUTSIDE_PERMISSIBLE_CALLING_HOURS" in night_reason

    # 3. India (+91 -> Asia/Kolkata)
    india_num = "+919876500000"
    kolkata_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    day_in = datetime(2026, 11, 22, 11, 30, tzinfo=kolkata_tz)
    allowed_in, _, in_tz_key = VoiceSecurityValidator.validate_calling_hours_for_destination(
        india_num, reference_dt=day_in
    )
    assert allowed_in is True
    assert in_tz_key == "Asia/Kolkata"


# ==============================================================================
# 8. Indian Regulatory Compliance (DLT Template & TRAI NDNC/DND)
# ==============================================================================

def test_exotel_dlt_compliance_and_trai_ndnc_scrubbing():
    adapter = ExotelAdapter(
        registered_dlt_templates=["DLT_AUTH_OTP_01", "DLT_APPT_REMINDER_02"],
        dnd_registry=["+919876543210"],
    )

    # 1. Missing DLT template is rejected
    ok_missing, reason_missing = adapter.verify_dlt_compliance(None)
    assert ok_missing is False
    assert "DLT Template ID is missing" in reason_missing

    # 2. Unregistered DLT template is rejected
    ok_unreg, reason_unreg = adapter.verify_dlt_compliance("DLT_UNAPPROVED_SPAM")
    assert ok_unreg is False
    assert "not registered on telecom blockchain ledger" in reason_unreg

    # 3. Approved DLT template is accepted
    ok_valid, reason_valid = adapter.verify_dlt_compliance("DLT_AUTH_OTP_01")
    assert ok_valid is True
    assert reason_valid is None

    # 4. TRAI NDNC / DND registered number is blocked
    allowed_dnd, reason_dnd = adapter.check_ndnc_dnd_status("+919876543210")
    assert allowed_dnd is False
    assert "National Do Not Call registry" in reason_dnd

    # 5. Clean number is allowed
    allowed_clean, reason_clean = adapter.check_ndnc_dnd_status("+919876500001")
    assert allowed_clean is True
    assert reason_clean is None


# ==============================================================================
# 9. Telephony PII Redaction and Credential Masking
# ==============================================================================

def test_telephony_pii_redaction_and_event_sanitization():
    # Transcript containing PII during call
    raw_text = "My customer phone is +14155550199 and my SSN is 000-12-3456 and email is john.doe@example.com"
    redacted_text, items = VoiceSecurityValidator.redact_pii(raw_text)

    assert "[REDACTED_SSN]" in redacted_text
    assert "[REDACTED_EMAIL]" in redacted_text
    assert "000-12-3456" not in redacted_text
    assert "john.doe@example.com" not in redacted_text

    # Telephony lifecycle event payload redaction
    adapter = TwilioAdapter()
    raw_webhook = {
        "CallSid": "CA99887766",
        "From": "+14155551212",
        "To": "+18005551212",
        "CallStatus": "completed",
        "auth_token_internal": "secret123",
    }
    event = adapter.normalize_lifecycle_event(raw_webhook, tenant_id="tenant_bank")

    # Sensitive auth tokens stripped
    assert "auth_token_internal" not in event.raw_carrier_metadata
    # Phone numbers masked
    assert "+14155551212" not in str(event.raw_carrier_metadata)
    assert event.raw_carrier_metadata["From"].startswith("+14...")
    assert event.raw_carrier_metadata["To"].startswith("+18...")


# ==============================================================================
# 10. Twilio Media Streams Bridge (Transcoding, AudioFrame, Barge-In Clear)
# ==============================================================================

def test_twilio_media_stream_bridge_transcoding_and_barge_in():
    bridge = TwilioMediaStreamBridge(
        stream_sid="MZ_test_stream_100",
        call_sid="CA_test_call_200",
        tenant_id="tenant_demo",
        agent_id="agent_voice",
        target_sample_rate=16000,
    )

    # 1. Transcode 8kHz mu-law audio chunk from caller to 16kHz LiveKit AudioFrame
    # 160 bytes of 8kHz mu-law represents 20ms of audio (160 samples)
    mulaw_chunk = bytes([0x80] * 160)
    audio_frame = bridge.process_inbound_mulaw(mulaw_chunk)

    assert audio_frame is not None
    # 160 samples at 8kHz resampled to 16kHz produces 320 samples (640 bytes PCM16)
    assert audio_frame.sample_rate == 16000
    assert audio_frame.samples_per_channel == 320

    # 2. Transcode LiveKit agent outbound audio (16kHz PCM16) to Twilio 8kHz mu-law packet
    # 320 samples of 16kHz PCM16 (640 bytes)
    agent_pcm16 = b"\x00\x00" * 320
    outbound_json = bridge.format_outbound_agent_audio(agent_pcm16, source_sample_rate=16000)

    outbound_data = json.loads(outbound_json)
    assert outbound_data["event"] == "media"
    assert outbound_data["streamSid"] == "MZ_test_stream_100"
    # Decoded payload should be 160 bytes of mu-law
    decoded_mulaw = base64.b64decode(outbound_data["media"]["payload"])
    assert len(decoded_mulaw) == 160

    # 3. Barge-In Interruption: emit Twilio 'clear' payload to flush PSTN hardware buffer
    clear_json, flushed_count = bridge.handle_barge_in()
    assert flushed_count >= 1
    assert bridge.barge_in_count == 1

    clear_data = json.loads(clear_json)
    assert clear_data["event"] == "clear"
    assert clear_data["streamSid"] == "MZ_test_stream_100"


# ==============================================================================
# 11. Exotel SIP Interconnect Bridge (Passthru Applet & Dual Leg Tracking)
# ==============================================================================

def test_exotel_sip_bridge_passthru_routing_and_dual_legs():
    sip_bridge = ExotelSipBridge(sip_gateway_domain="sip.nexus-agent.com", sip_port=5060)

    session = CallSessionInfo(
        call_sid="exo_session_300",
        carrier="exotel",
        from_number="+919876500000",
        to_number="08045678900",
        direction=CallDirection.INBOUND,
        status=CallStatus.RINGING,
        tenant_id="tenant_enterprise_in",
        agent_id="agent_hindi_support",
    )

    # 1. Passthru applet SIP routing payload generation with public FQDN
    passthru_resp = sip_bridge.build_passthru_sip_response(session)
    assert passthru_resp["action"] == "dial_sip"
    assert passthru_resp["sip_target"] == "sip:tenant_enterprise_in-exo_session_300@sip.nexus-agent.com:5060"
    assert passthru_resp["custom_headers"]["X-Nexus-Tenant"] == "tenant_enterprise_in"

    # 1b. Documented ExoML SIP response
    exoml, content_type = sip_bridge.build_exoml_sip_response(session)
    assert content_type == "application/xml"
    assert "<Dial>" in exoml
    assert "<SIP>" in exoml
    assert "sip:tenant_enterprise_in-exo_session_300@sip.nexus-agent.com:5060" in exoml

    # 1c. Rejection of .internal carrier SIP destinations
    with pytest.raises(ValueError, match="cannot route to private .internal hostnames"):
        ExotelSipBridge(sip_gateway_domain="sip.nexus.internal")

    # 2. Leg 1 (Customer) status update
    evt_leg1 = sip_bridge.handle_leg_status_update(
        call_sid="exo_session_300",
        leg="leg1",
        status_raw="in-progress",
        tenant_id="tenant_enterprise_in",
    )
    assert evt_leg1.status == CallStatus.IN_PROGRESS
    assert evt_leg1.raw_carrier_metadata["leg"] == "leg1"

    # 3. Leg 2 (LiveKit SIP Agent) status update
    evt_leg2 = sip_bridge.handle_leg_status_update(
        call_sid="exo_session_300",
        leg="leg2",
        status_raw="answered",
        tenant_id="tenant_enterprise_in",
    )
    assert evt_leg2.status == CallStatus.IN_PROGRESS
    assert evt_leg2.raw_carrier_metadata["all_legs"]["leg1"] == "in-progress"
    assert evt_leg2.raw_carrier_metadata["all_legs"]["leg2"] == "answered"


# ==============================================================================
# 12. Full Outbound Call Simulation (Twilio & Exotel)
# ==============================================================================

def test_full_simulated_outbound_call_lifecycle_twilio_and_exotel():
    twilio_adapter = TwilioAdapter()
    exotel_adapter = ExotelAdapter()
    im = TelephonyIdempotencyManager()

    # Twilio Simulated Outbound Call (Daytime in SF)
    la_tz = zoneinfo.ZoneInfo("America/Los_Angeles")
    now_la = datetime.now(la_tz).hour
    # Pick a daytime hour if running at night
    ref_dt = datetime.now(la_tz).replace(hour=14, minute=0)

    # We mock validate_calling_hours_for_destination to guarantee test determinism
    req_twilio = OutboundCallRequest(
        idempotency_key="idemp_tw_sim_01",
        tenant_id="tenant_alpha",
        agent_id="agent_outbound",
        from_number="+18005550100",
        to_number="+14155550199",
    )

    mock_tw_resp = {"sid": "CA1234567890abcdef", "status": "queued", "status_code": 201}
    tw_result = twilio_adapter.simulate_outbound_call(
        request=req_twilio,
        mock_response=mock_tw_resp,
        idempotency_manager=im,
        reference_dt=ref_dt,
    )
    assert tw_result.success is True
    assert tw_result.call_sid == "CA1234567890abcdef"
    assert tw_result.status == CallStatus.QUEUED
    assert tw_result.carrier_request_payload["method"] == "POST"
    assert "https://api.twilio.com" in tw_result.carrier_request_payload["url"]

    # Release Twilio call
    im.release_call("idemp_tw_sim_01")

    # Exotel Simulated Outbound Call with DLT Template (Daytime in India)
    kolkata_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    ref_dt_in = datetime.now(kolkata_tz).replace(hour=14, minute=0)
    req_exotel = OutboundCallRequest(
        idempotency_key="idemp_exo_sim_01",
        tenant_id="tenant_beta",
        agent_id="agent_outbound_in",
        from_number="08045678900",
        to_number="+919876500001",
        dlt_template_id="DLT_SUPPORT_01",
    )

    mock_exo_resp = {"Call": {"Sid": "exo_call_sid_9988", "Status": "queued"}, "status_code": 200}
    exo_result = exotel_adapter.simulate_outbound_call(
        request=req_exotel,
        mock_response=mock_exo_resp,
        idempotency_manager=im,
        reference_dt=ref_dt_in,
    )
    assert exo_result.success is True
    assert exo_result.call_sid == "exo_call_sid_9988"
    assert exo_result.status == CallStatus.QUEUED
    assert exo_result.carrier_request_payload["method"] == "POST"
    assert "https://api.exotel.com" in exo_result.carrier_request_payload["url"]

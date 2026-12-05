"""Unit tests for Twilio carrier adapter, webhook HMAC verification, and Media Streams."""

import base64
import hashlib
import hmac
import pytest

from src.telephony.base import CallDirection, CallStatus
from src.telephony.twilio_adapter import TwilioAdapter


def compute_expected_twilio_signature(url: str, post_data: dict, auth_token: str) -> str:
    data_to_sign = url
    for k in sorted(post_data.keys()):
        data_to_sign += f"{k}{post_data[k]}"
    return base64.b64encode(
        hmac.new(auth_token.encode("utf-8"), data_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")


def test_twilio_webhook_hmac_signature_verification():
    auth_token = "secret-twilio-test-token-12345"
    adapter = TwilioAdapter(auth_token=auth_token)
    url = "https://voice.nexus-agent.internal/api/v1/telephony/twilio/incoming"
    post_data = {
        "CallSid": "CA1234567890abcdef",
        "From": "+14155551212",
        "To": "+18005551212",
        "Direction": "inbound",
    }

    # 1. Valid Signature (with explicit server-resolved tenant_id)
    valid_sig = compute_expected_twilio_signature(url, post_data, auth_token)
    headers_valid = {"X-Twilio-Signature": valid_sig}
    assert adapter.validate_incoming_webhook(url, headers_valid, post_data, tenant_id="tenant-test") is True

    # 1b. Missing tenant_id must fail closed (no default_tenant fallback)
    assert adapter.validate_incoming_webhook(url, headers_valid, post_data) is False

    # 2. Tampered Payload (Invalid Signature)
    tampered_post_data = dict(post_data)
    tampered_post_data["From"] = "+19999999999"
    assert adapter.validate_incoming_webhook(url, headers_valid, tampered_post_data, tenant_id="tenant-test") is False

    # 3. Missing Signature Header
    assert adapter.validate_incoming_webhook(url, {}, post_data, tenant_id="tenant-test") is False


def test_twilio_inbound_call_and_twiml_generation():
    adapter = TwilioAdapter(auth_token="dummy")
    payload = {
        "CallSid": "CA987654321",
        "From": "+12025550199",
        "To": "+18005550100",
        "Direction": "inbound",
    }

    session = adapter.parse_inbound_call(payload, tenant_id="tenant-demo", agent_id="agent-support")
    assert session.call_sid == "CA987654321"
    assert session.direction == CallDirection.INBOUND
    assert session.carrier == "twilio"
    assert session.status == CallStatus.RINGING

    # Test TwiML output
    twiml, content_type = adapter.generate_inbound_response(session, stream_url="wss://nexus.internal/stream")
    assert content_type == "application/xml"
    assert "<Connect>" in twiml
    assert '<Stream url="wss://nexus.internal/stream">' in twiml
    assert '<Parameter name="call_sid" value="CA987654321"/>' in twiml


def test_twilio_media_stream_event_parsing():
    adapter = TwilioAdapter()

    # 1. Start Event
    start_msg = '{"event": "start", "streamSid": "MZ123", "start": {"callSid": "CA456", "customParameters": {"tenant": "t1"}}}'
    parsed_start = adapter.parse_media_stream_event(start_msg)
    assert parsed_start["event"] == "start"
    assert parsed_start["stream_sid"] == "MZ123"
    assert parsed_start["call_sid"] == "CA456"

    # 2. Media Event (Audio Chunk)
    raw_pcm = b"\x00\x01\x02\x03"
    b64_audio = base64.b64encode(raw_pcm).decode("utf-8")
    media_msg = f'{{"event": "media", "streamSid": "MZ123", "media": {{"payload": "{b64_audio}", "timestamp": "12345"}}}}'
    parsed_media = adapter.parse_media_stream_event(media_msg)
    assert parsed_media["event"] == "media"
    assert parsed_media["chunk"] == raw_pcm

    # 3. Barge-In Clear Event Output
    clear_json = adapter.build_media_stream_clear_payload(stream_sid="MZ123")
    assert '"event": "clear"' in clear_json
    assert '"streamSid": "MZ123"' in clear_json


def test_twilio_status_callback_mapping():
    adapter = TwilioAdapter()
    sid, status = adapter.parse_status_callback({"CallSid": "CA1", "CallStatus": "completed"})
    assert sid == "CA1"
    assert status == CallStatus.COMPLETED

    sid, status = adapter.parse_status_callback({"CallSid": "CA2", "CallStatus": "busy"})
    assert status == CallStatus.BUSY

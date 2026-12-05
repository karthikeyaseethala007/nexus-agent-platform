"""Unit tests for the official TwilioRequestValidator specification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import pytest

from src.telephony.twilio_validator import TwilioRequestValidator


def test_twilio_validator_form_parameters_and_repeated_values():
    auth_token = "1234567890abcdef1234567890abcdef"
    validator = TwilioRequestValidator(auth_token=auth_token)
    url = "https://voice.nexus-agent.com/api/v1/telephony/twilio/callback"

    # Form parameters including repeated parameter values (e.g. StatusCallbackEvent)
    params = {
        "CallSid": "CA111222333",
        "From": "+14155550100",
        "To": "+18005550199",
        "StatusCallbackEvent": ["answered", "initiated", "completed"],  # Repeated values
    }

    # Compute valid signature
    valid_sig = validator.compute_signature(url, params)
    assert validator.validate(url, params, valid_sig) is True

    # Tampered parameter value
    tampered_params = dict(params, From="+19999999999")
    assert validator.validate(url, tampered_params, valid_sig) is False

    # Tampered URL (scheme or path mismatch)
    tampered_url = "http://voice.nexus-agent.com/api/v1/telephony/twilio/callback"
    assert validator.validate(tampered_url, params, valid_sig) is False

    # Malformed signature
    assert validator.validate(url, params, "invalid_base64_sig") is False


def test_twilio_validator_json_payload_with_body_sha256():
    auth_token = "secret_twilio_token_999"
    validator = TwilioRequestValidator(auth_token=auth_token)
    base_url = "https://voice.nexus-agent.com/api/v1/telephony/twilio/json_webhook"

    raw_json_body = '{"event": "call.completed", "call_sid": "CA999", "duration": 120}'

    # Build official Twilio JSON URL with bodySHA256 query parameter
    full_url = TwilioRequestValidator.build_twilio_json_url(base_url, raw_json_body)
    assert "bodySHA256=" in full_url

    # Signature is computed over the full URL with empty POST params
    valid_sig = validator.compute_signature(full_url, params=None)

    # 1. Valid JSON payload
    assert validator.validate(full_url, raw_json_body, valid_sig) is True

    # 2. Tampered JSON body (hash mismatch)
    tampered_body = '{"event": "call.completed", "call_sid": "CA999", "duration": 999}'
    assert validator.validate(full_url, tampered_body, valid_sig) is False

    # 3. Missing bodySHA256 in URL
    assert validator.validate(base_url, raw_json_body, valid_sig) is False

"""Unit tests for Voice Security Validator: PII redaction, toll fraud defense, and calling hours."""

import pytest

from src.core.security import VoiceSecurityValidator


def test_pii_credit_card_redaction_with_luhn():
    # Valid Visa card number: 4242 4242 4242 4242 (passes Luhn)
    text_with_card = "My card number is 4242424242424242 and expires next year."
    redacted, items = VoiceSecurityValidator.redact_pii(text_with_card)
    assert "[REDACTED_PAYMENT_CARD]" in redacted
    assert "4242424242424242" not in redacted
    assert "PAYMENT_CARD" in items

    # Non-card 16-digit sequence that fails Luhn (should NOT be falsely redacted as card)
    text_with_invalid = "The serial number is 1111222233334445."
    redacted_inv, items_inv = VoiceSecurityValidator.redact_pii(text_with_invalid)
    assert "PAYMENT_CARD" not in items_inv


def test_pii_ssn_aadhaar_and_email_redaction():
    # Valid Aadhaar dummy test number: 2345 6789 0124 (passes Verhoeff algorithm)
    text = "Contact me at alice@nexus.ai. My SSN is 123-45-6789 and Aadhaar is 2345 6789 0124."
    redacted, items = VoiceSecurityValidator.redact_pii(text)

    assert "[REDACTED_EMAIL]" in redacted
    assert "[REDACTED_SSN]" in redacted
    assert "[REDACTED_AADHAAR]" in redacted
    assert "alice@nexus.ai" not in redacted
    assert "123-45-6789" not in redacted
    assert "2345 6789 0124" not in redacted
    assert "EMAIL" in items
    assert "US_SSN" in items
    assert "INDIAN_AADHAAR" in items


def test_outbound_destination_toll_fraud_defense():
    blocked_patterns = [r"^\+?1?900", r"^\+?1?888", r"^\+?1?809"]

    # 1. 1-900 Premium toll fraud number -> Blocked
    allowed, reason = VoiceSecurityValidator.validate_outbound_destination("+19005551212", blocked_patterns)
    assert allowed is False
    assert "toll fraud" in reason

    # 2. 809 Caribbean toll fraud number -> Blocked
    allowed, reason = VoiceSecurityValidator.validate_outbound_destination("+18095551212", blocked_patterns)
    assert allowed is False

    # 3. Legitimate US number -> Allowed
    allowed, reason = VoiceSecurityValidator.validate_outbound_destination("+14155551212", blocked_patterns)
    assert allowed is True
    assert reason is None

    # 4. Legitimate Indian number -> Allowed
    allowed, reason = VoiceSecurityValidator.validate_outbound_destination("+919876543210", blocked_patterns)
    assert allowed is True


def test_calling_hours_compliance():
    # 2 PM (14:00) -> Allowed
    assert VoiceSecurityValidator.validate_calling_hours(local_hour=14, start_hour=9, end_hour=21) is True

    # 9 AM (09:00) -> Allowed
    assert VoiceSecurityValidator.validate_calling_hours(local_hour=9, start_hour=9, end_hour=21) is True

    # 2 AM (02:00) -> Blocked (TCPA / TRAI violation)
    assert VoiceSecurityValidator.validate_calling_hours(local_hour=2, start_hour=9, end_hour=21) is False

    # 10 PM (22:00) -> Blocked
    assert VoiceSecurityValidator.validate_calling_hours(local_hour=22, start_hour=9, end_hour=21) is False

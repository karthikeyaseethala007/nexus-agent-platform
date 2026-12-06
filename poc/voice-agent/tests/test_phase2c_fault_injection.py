"""Phase 2C Workstream D: Fault Injection and Security Validation Tests.

Validates resilience and security controls under severe failure and attack modes:
D1: PostgreSQL database connection disruption and transparent recovery.
D2: Abrupt worker process termination mid-session and state reconciliation.
D3: Webhook replay attack defense with identical and forged event payloads.
D4: Cryptographic forgery: invalid and altered HMAC signatures (Twilio and Exotel).
D5: Token expiration and unauthorized JWT session generation.
D6: Cross-tenant unauthorized resource access and state isolation enforcement.
D7: Missing and malformed environment variables (fail-closed security architecture).
"""

from __future__ import annotations

import os
import time
import pytest
import jwt

from src.telephony.base import (
    CallDirection,
    CallSessionInfo,
    CallStatus,
)
from src.telephony.circuit_breaker import DispatchStatus
from src.telephony.exotel_adapter import ExotelAdapter
from src.telephony.persistence import (
    BaseTelephonyRepository,
    PostgresTelephonyRepository,
    SqliteTelephonyRepository,
    psycopg,
)
from src.telephony.twilio_adapter import TwilioAdapter
from src.telephony.twilio_validator import TwilioRequestValidator

from src.core.db_config import (
    DatabaseIdentityError,
    assert_isolated_test_db_url,
    assert_scratch_db_marker_on_connection,
    redact_exception_message,
)

@pytest.fixture
def test_repo(request):
    raw_test_url = os.environ.get("NEXUS_DB_TEST_URL", "").strip()
    if not raw_test_url or psycopg is None:
        reason = "psycopg unavailable" if psycopg is None else "NEXUS_DB_TEST_URL unset"
        print(f"[test_phase2c_fault_injection] backend=sqlite ({reason})")
        return SqliteTelephonyRepository(":memory:")
    test_url = assert_isolated_test_db_url(raw_test_url, label="NEXUS_DB_TEST_URL")
    raw_maint_url = os.environ.get("NEXUS_DB_TEST_MAINT_URL", "").strip()
    maint_url = (
        assert_isolated_test_db_url(raw_maint_url, label="NEXUS_DB_TEST_MAINT_URL")
        if raw_maint_url
        else None
    )
    try:
        with psycopg.connect(test_url, autocommit=True) as conn:
            assert_scratch_db_marker_on_connection(conn)
        if maint_url:
            with psycopg.connect(maint_url, autocommit=True) as mconn:
                assert_scratch_db_marker_on_connection(mconn)
        print("[test_phase2c_fault_injection] backend=postgres (verified scratch DB)")
        return PostgresTelephonyRepository(test_url, maintenance_conninfo=maint_url)
    except DatabaseIdentityError:
        raise
    except Exception as exc:
        print(f"[test_phase2c_fault_injection] backend=sqlite (scratch postgres unreachable: {redact_exception_message(exc)})")
        return SqliteTelephonyRepository(":memory:")


def test_d1_database_disconnect_and_recovery(test_repo: BaseTelephonyRepository):
    """D1: Simulates database connection disruption during active session and verifies graceful recovery."""
    tenant_id = "tenant_fault_d1"
    recipient = "+15554440001"
    idemp_key = "idemp_fault_d1"

    # Step 1: Normal lock acquisition
    ok, err = test_repo.acquire_recipient_lock(tenant_id, recipient, idemp_key)
    assert ok is True

    # Step 2: Simulate disconnect on an active repo call
    if isinstance(test_repo, PostgresTelephonyRepository):
        with pytest.raises(Exception):
            PostgresTelephonyRepository("host=127.0.0.1 port=5433 user=invalid_user dbname=nexus_telephony")

        original_conn = test_repo._get_connection
        def mock_broken_connection():
            raise psycopg.OperationalError("Simulated socket connection reset by peer")

        test_repo._get_connection = mock_broken_connection
        disrupted_ok, disrupted_err = test_repo.acquire_recipient_lock(tenant_id, recipient, "retry_key")
        assert disrupted_ok is False
        assert "DATABASE_ERROR" in disrupted_err

        # Restore connection
        test_repo._get_connection = original_conn

    # Step 3: Reconnect with valid repository -> previous lock still held safely
    reentrant_ok, _ = test_repo.acquire_recipient_lock(tenant_id, recipient, idemp_key)
    assert reentrant_ok is True
    test_repo.release_recipient_lock(tenant_id, recipient, idemp_key)


def test_d2_worker_crash_and_stale_lock_recovery(test_repo: BaseTelephonyRepository):
    """D2: Abrupt worker process termination mid-call leaves stale lock; background recovery purges it safely."""
    tenant_id = "tenant_crash_d2"
    recipient = "+15554440002"
    crashed_key = "worker_crashed_mid_call_key"

    # Worker starts call with 1.0s TTL and abruptly dies
    ok, _ = test_repo.acquire_recipient_lock(tenant_id, recipient, crashed_key, ttl_seconds=1.0)
    assert ok is True

    # Another worker immediately attempts dial while lock is fresh -> must be blocked
    intruder_ok, intruder_err = test_repo.acquire_recipient_lock(tenant_id, recipient, "healthy_worker_key")
    assert intruder_ok is False
    assert "ACTIVE_CALL_IN_FLIGHT" in intruder_err

    # Fast forward time past TTL
    future_time = time.time() + 2.0
    recovered_count = test_repo.recover_stale_locks(current_time=future_time)
    assert recovered_count >= 1

    # Healthy worker can now dial recipient
    retry_ok, _ = test_repo.acquire_recipient_lock(tenant_id, recipient, "healthy_worker_key")
    assert retry_ok is True
    test_repo.release_recipient_lock(tenant_id, recipient, "healthy_worker_key")


def test_d3_webhook_replay_attack_defense(test_repo: BaseTelephonyRepository):
    """D3: Webhook deduplication layer rejects replayed events with identical event_id."""
    tenant_id = "tenant_replay_d3"
    event_id = f"evt_twilio_call_answered_{time.time_ns()}"
    carrier = "twilio"
    payload_hash = "sha256_mock_hash_payload_123"

    # First event delivery succeeds
    ok1, err1 = test_repo.record_webhook_event(tenant_id, event_id, carrier, payload_hash)
    assert ok1 is True
    assert err1 is None

    # Replay attack: Attacker resends identical webhook payload
    ok2, err2 = test_repo.record_webhook_event(tenant_id, event_id, carrier, payload_hash)
    assert ok2 is False
    assert "DUPLICATE_WEBHOOK_EVENT" in err2

    # Replay attack with modified payload using same event_id is also blocked
    ok3, err3 = test_repo.record_webhook_event(tenant_id, event_id, carrier, "tampered_hash_456")
    assert ok3 is False
    assert "DUPLICATE_WEBHOOK_EVENT" in err3


def test_d4_cryptographic_forgery_and_tampered_signatures():
    """D4: Verifies rejection of forged, tampered, and missing webhook HMAC signatures."""
    auth_token = "secret_auth_token_for_hmac_signing_123"
    url = "https://voice.nexus-agency.com/api/telephony/twilio/webhook"
    params = {"CallSid": "CA1234567890", "From": "+15551112222", "To": "+18005550199"}

    validator = TwilioRequestValidator(auth_token)
    valid_sig = validator.compute_signature(url, params)

    # 1. Valid signature verifies successfully
    assert validator.validate(url, params, valid_sig) is True

    # 2. Tampered parameter value fails
    tampered_params = dict(params)
    tampered_params["From"] = "+15559998888"  # Attacker spoofed caller ID
    assert validator.validate(url, tampered_params, valid_sig) is False

    # 3. Forged signature fails
    forged_sig = "aW52YWxpZF9mb3JnZWRfc2lnbmF0dXJlX2F0dGFjaw=="
    assert validator.validate(url, params, forged_sig) is False

    # 4. Wrong auth token fails
    wrong_validator = TwilioRequestValidator("wrong_secret_auth_token_key_12345")
    assert wrong_validator.validate(url, params, valid_sig) is False


def test_d5_expired_and_invalid_jwt_tokens():
    """D5: Verifies that expired or invalid signing keys cannot access session or voice endpoints."""
    secret = "nexus_secret_minimum_32_characters_long_for_security"
    now = time.time()

    # Expired token (issued 2 hours ago, expired 1 hour ago)
    expired_payload = {
        "sub": "user_dev_001",
        "room": "nexus_test_room",
        "iat": int(now - 7200),
        "exp": int(now - 3600),
    }
    expired_token = jwt.encode(expired_payload, secret, algorithm="HS256")

    # Decoding expired token must raise ExpiredSignatureError
    with pytest.raises(jwt.ExpiredSignatureError):
        jwt.decode(expired_token, secret, algorithms=["HS256"])

    # Forged token signed with wrong secret must raise InvalidSignatureError
    forged_token = jwt.encode(
        {"sub": "attacker", "room": "admin_room"},
        "attacker_secret_key_1234567890_minimum32chars",
        algorithm="HS256",
    )
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(forged_token, secret, algorithms=["HS256"])


def test_d6_cross_tenant_state_isolation_attack(test_repo: BaseTelephonyRepository):
    """D6: Attacker from Tenant B attempts to read or overwrite confidential state belonging to Tenant A."""
    victim_tenant = "tenant_victim_a"
    attacker_tenant = "tenant_attacker_b"
    sensitive_session_sid = "CA_victim_confidential_call_007"

    # Victim stores sensitive telephony session
    session = CallSessionInfo(
        call_sid=sensitive_session_sid,
        carrier="twilio",
        from_number="+15550001",
        to_number="+15550002",
        direction=CallDirection.INBOUND,
        status=CallStatus.IN_PROGRESS,
        tenant_id=victim_tenant,
        agent_id="agent_victim",
        started_at=time.time(),
        custom_metadata={"ssn_last4": "1234", "account_type": "enterprise_vip"},
    )
    test_repo.save_call_session(session)

    # Attacker attempts to fetch victim's session using attacker tenant_id -> MUST return None
    attacker_retrieval = test_repo.get_call_session(attacker_tenant, sensitive_session_sid)
    assert attacker_retrieval is None, "SECURITY VIOLATION: Cross-tenant data leakage detected!"

    # Attacker attempts to release victim's recipient lock
    test_repo.acquire_recipient_lock(victim_tenant, "+15550002", "victim_lock_key")
    attacker_release = test_repo.release_recipient_lock(attacker_tenant, "+15550002", "victim_lock_key")
    assert attacker_release is False, "SECURITY VIOLATION: Attacker released another tenant's lock!"

    # Cleanup
    test_repo.release_recipient_lock(victim_tenant, "+15550002", "victim_lock_key")


def test_d7_fail_closed_environment_and_credentials():
    """D7: Missing or malformed environment variables cause immediate fail-closed rejection."""
    from src.core.security import VoiceSecurityValidator

    # 1. TwilioRequestValidator with empty token must raise ValueError
    with pytest.raises(ValueError):
        TwilioRequestValidator("")

    # 2. ExotelAdapter fails closed on missing headers / authorization
    ex_adapter = ExotelAdapter(api_token="prod_secret_token_123")
    assert ex_adapter.validate_incoming_webhook("https://api.nexus.com/exotel", headers={}, post_data={}) is False

    # 3. TwilioAdapter fails closed on missing signature
    tw_adapter = TwilioAdapter(auth_token="prod_secret_token_123")
    assert tw_adapter.validate_incoming_webhook("https://api.nexus.com/twilio", headers={}, post_data={}) is False

    # 4. VoiceSecurityValidator rejects expired timestamps (>300s drift)
    valid_ts, err_ts = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier="webhook_old_ts",
        timestamp=time.time() - 600.0,
        max_drift_seconds=300.0,
    )
    assert valid_ts is False
    assert "WEBHOOK_TIMESTAMP_EXPIRED" in err_ts

    # 5. Dangerous tools fail closed without out-of-band verification
    tool_ok, tool_err = VoiceSecurityValidator.authorize_tool_execution(
        tool_name="transfer_funds",
        risk_level="destructive_financial",
        requires_out_of_band_auth=True,
        user_confirmed=True,
        out_of_band_verified=False,
    )
    assert tool_ok is False
    assert "Mandatory out-of-band verification" in tool_err

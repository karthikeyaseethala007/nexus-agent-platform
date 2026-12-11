"""
Tests for Voice Security: Durable Webhook Replay Deduplication, Twilio Signature Validation,
Exotel Authentication, WebSocket Lifecycle, and Audio Framing Validation.
Phase 3A.3.1 Security Remediation
"""

import asyncio
import base64
import concurrent.futures
import hashlib
import os
import pytest
import time

from src.core.security import VoiceSecurityValidator
from src.telephony.persistence import SqliteTelephonyRepository, PostgresTelephonyRepository, psycopg
from src.telephony.twilio_validator import TwilioRequestValidator
from src.telephony.exotel_stream_handler import ExotelVoiceStreamHandler
from src.telephony.twilio_stream_handler import TwilioMediaStreamHandler

from src.core.db_config import get_runtime_db_url


@pytest.fixture(autouse=True)
def _restore_durable_telephony_repo():
    previous = VoiceSecurityValidator.get_durable_telephony_repo()
    try:
        yield
    finally:
        VoiceSecurityValidator.set_durable_telephony_repo(previous)


def _runtime_pg_uri() -> str:
    return get_runtime_db_url()


# ---------------------------------------------------------------------------
# Test 1: Durable Webhook Replay Protection & Multi-Worker Behavior
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_durable_webhook_replay_protection_postgres():
    """
    Validates durable shared deduplication:
    1. First webhook submission succeeds.
    2. Replay in same worker is rejected.
    3. Worker restarts (new instance): replay is still rejected from durable database.
    4. Multi-worker concurrent race: exactly 1 succeeds, others rejected.
    """
    if psycopg is None:
        pytest.skip("psycopg not available")

    runtime_uri = _runtime_pg_uri()
    pg_repo = PostgresTelephonyRepository(runtime_uri)
    VoiceSecurityValidator.set_durable_telephony_repo(pg_repo)

    tenant_id = "tenant_voice_sec_001"
    event_id = f"evt_webhook_{time.time()}_unique"
    ts = time.time()

    # 1. First presentation succeeds
    ok1, err1 = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier=event_id,
        timestamp=ts,
        tenant_id=tenant_id,
        carrier="twilio",
    )
    assert ok1 is True
    assert err1 is None

    # 2. Immediate replay in same worker is rejected
    ok2, err2 = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier=event_id,
        timestamp=ts,
        tenant_id=tenant_id,
        carrier="twilio",
    )
    assert ok2 is False
    assert "REPLAY_ATTACK_DETECTED" in err2

    # 3. Simulate second worker / restart with separate repo connection
    fresh_repo = PostgresTelephonyRepository(runtime_uri)
    VoiceSecurityValidator.set_durable_telephony_repo(fresh_repo)

    ok3, err3 = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier=event_id,
        timestamp=ts,
        tenant_id=tenant_id,
        carrier="twilio",
    )
    assert ok3 is False
    assert "REPLAY_ATTACK_DETECTED" in err3

    # 4. Multi-worker concurrent race on a new event ID
    race_event_id = f"evt_race_{time.time()}"
    results = []

    def submit_event():
        return VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
            identifier=race_event_id,
            timestamp=time.time(),
            tenant_id=tenant_id,
            carrier="exotel",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(submit_event) for _ in range(10)]
        for f in concurrent.futures.as_completed(futures):
            results.append(f.result())

    successes = [r for r in results if r[0] is True]
    replays = [r for r in results if r[0] is False]
    assert len(successes) == 1, f"Expected exactly 1 success in concurrent race, got {len(successes)}"
    assert len(replays) == 9


# ---------------------------------------------------------------------------
# Test 2: Twilio Webhook Signature Validation (Official RequestValidator)
# ---------------------------------------------------------------------------
@pytest.mark.unit
def test_twilio_signature_official_validation():
    auth_token = "1234567890abcdef1234567890abcdef"
    validator = TwilioRequestValidator(auth_token)

    url = "https://voice.nexus.domain/api/v1/telephony/twilio/incoming"
    params = {"CallSid": "CA1234567890", "From": "+18005550199", "To": "+18005550100"}

    # Compute valid signature
    valid_sig = validator.compute_signature(url, params)
    assert validator.validate(url, params, valid_sig) is True

    # Tampered signature
    assert validator.validate(url, params, "invalid_tampered_sig==") is False

    # Tampered URL
    assert validator.validate(url + "/extra", params, valid_sig) is False

    # Tampered parameters
    tampered_params = dict(params)
    tampered_params["From"] = "+19995550199"
    assert validator.validate(url, tampered_params, valid_sig) is False


# ---------------------------------------------------------------------------
# Test 3: Exotel Webhook Authorization Token Validation
# ---------------------------------------------------------------------------
@pytest.mark.unit
def test_exotel_auth_token_validation():
    expected_token = "exotel_secret_webhook_token_888999"
    headers_valid = {"Authorization": f"Bearer {expected_token}"}
    headers_invalid = {"Authorization": "Bearer wrong_token"}

    # Valid token (explicit tenant_id)
    assert VoiceSecurityValidator.validate_exotel_token(headers_valid, expected_token, tenant_id="tenant-test") is True

    # Missing tenant_id fails closed
    assert VoiceSecurityValidator.validate_exotel_token(headers_valid, expected_token) is False

    # Invalid token
    assert VoiceSecurityValidator.validate_exotel_token(headers_invalid, expected_token, tenant_id="tenant-test") is False

    # Missing token header
    assert VoiceSecurityValidator.validate_exotel_token({}, expected_token, tenant_id="tenant-test") is False


# ---------------------------------------------------------------------------
# Test 4: Exotel WebSocket Streaming Lifecycle & Framing Security
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_exotel_websocket_lifecycle_and_framing():
    handler = ExotelVoiceStreamHandler(sample_rate=16000)

    # 1. Media received BEFORE start event -> rejected
    unstarted_res = await handler.handle_message(
        '{"event": "media", "media": {"payload": "QUJDRA=="}}'
    )
    assert unstarted_res["status"] == "error"
    assert unstarted_res["error"] == "UNEXPECTED_EVENT_BEFORE_START"

    # 2. Send start event
    start_res = await handler.handle_message(
        '{"event": "start", "callSid": "EX12345"}'
    )
    assert start_res["status"] == "ok"

    # 3. Valid 16-bit linear PCM audio frame (even length, e.g. 320 bytes)
    valid_pcm = b"\x00\x00" * 160  # 320 bytes
    valid_b64 = base64.b64encode(valid_pcm).decode("ascii")
    media_res = await handler.handle_message(
        f'{{"event": "media", "media": {{"payload": "{valid_b64}"}}}}'
    )
    assert media_res["status"] == "ok"
    assert media_res["bytes_received"] == 320

    # 4. Unaligned PCM frame (odd byte length: 3 bytes) -> rejected
    odd_pcm = b"\x00\x01\x02"
    odd_b64 = base64.b64encode(odd_pcm).decode("ascii")
    odd_res = await handler.handle_message(
        f'{{"event": "media", "media": {{"payload": "{odd_b64}"}}}}'
    )
    assert odd_res["status"] == "error"
    assert odd_res["error"] == "UNALIGNED_PCM_FRAME"

    # 5. Corrupt Base64 -> rejected
    corrupt_res = await handler.handle_message(
        '{"event": "media", "media": {"payload": "not_valid_base64!!!"}}'
    )
    assert corrupt_res["status"] == "error"
    assert "INVALID_BASE64" in corrupt_res["error"]

    # 6. Malformed JSON -> rejected
    malformed_res = await handler.handle_message("this is not json at all")
    assert malformed_res["status"] == "error"
    assert malformed_res["error"] == "MALFORMED_JSON"

    # 7. Stop event transitions to stopped
    stop_res = await handler.handle_message('{"event": "stop"}')
    assert stop_res["status"] == "ok"

    # 8. Media received AFTER stop -> rejected
    stopped_res = await handler.handle_message(
        f'{{"event": "media", "media": {{"payload": "{valid_b64}"}}}}'
    )
    assert stopped_res["status"] == "error"
    assert stopped_res["error"] == "STREAM_ALREADY_STOPPED"


# ---------------------------------------------------------------------------
# Test 5: Twilio WebSocket Media Stream Framing Security
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_twilio_websocket_framing_and_lifecycle():
    handler = TwilioMediaStreamHandler(target_sample_rate=16000)

    # 1. Media before start
    unstarted = await handler.handle_message('{"event": "media", "media": {"payload": "ABCD"}}')
    assert unstarted["status"] == "error"
    assert unstarted["error"] == "MEDIA_RECEIVED_BEFORE_START"

    # 2. Connected and Start
    await handler.handle_message('{"event": "connected"}')
    await handler.handle_message('{"event": "start", "start": {"streamSid": "MZ123", "callSid": "CA123"}}')

    # 3. Valid G.711 mu-law chunk (e.g. 160 bytes)
    mulaw_data = b"\xff" * 160
    b64_data = base64.b64encode(mulaw_data).decode("ascii")
    res_ok = await handler.handle_message(f'{{"event": "media", "media": {{"payload": "{b64_data}"}}}}')
    assert res_ok["status"] == "ok"
    assert res_ok["chunk_size_bytes"] == 160

    # 4. Empty payload -> ignored
    res_empty = await handler.handle_message('{"event": "media", "media": {"payload": ""}}')
    assert res_empty["status"] == "ignored"

    # 5. Corrupt Base64 -> error
    res_corrupt = await handler.handle_message('{"event": "media", "media": {"payload": "!!corrupt=="}}')
    assert res_corrupt["status"] == "error"
    assert "INVALID_BASE64" in res_corrupt["error"]

    # 6. Stop
    await handler.handle_message('{"event": "stop"}')
    res_post_stop = await handler.handle_message(f'{{"event": "media", "media": {{"payload": "{b64_data}"}}}}')
    assert res_post_stop["status"] == "error"
    assert res_post_stop["error"] == "STREAM_ALREADY_STOPPED"


# ---------------------------------------------------------------------------
# Test 6: Cross-Process Replay Protection & Database Reconnect
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_durable_webhook_replay_protection_separate_process_and_reconnect():
    """
    Validates durable webhook replay defense across completely separate OS processes
    and simulated database disconnects:
    1. Process A records webhook in PostgreSQL and exits.
    2. Connection is dropped.
    3. Separate OS subprocess (Process B) boots fresh, reconnects to PostgreSQL,
       and presents identical event -> strictly rejected with REPLAY_ATTACK_DETECTED.
    """
    if psycopg is None:
        pytest.skip("psycopg not available")

    import subprocess
    import sys

    tenant_id = "tenant_subprocess_sec_002"
    event_id = f"evt_crossproc_{time.time()}_xyz"
    ts = time.time()

    runtime_uri = _runtime_pg_uri()

    # Step 1: Record in this process
    repo1 = PostgresTelephonyRepository(runtime_uri)
    VoiceSecurityValidator.set_durable_telephony_repo(repo1)
    ok, err = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
        identifier=event_id,
        timestamp=ts,
        tenant_id=tenant_id,
        carrier="twilio",
    )
    assert ok is True
    # Explicitly close connection to simulate disconnect
    del repo1

    # Step 2: Spawn an isolated OS subprocess to attempt replay attack
    script = f"""
import sys
from src.core.security import VoiceSecurityValidator
from src.telephony.persistence import PostgresTelephonyRepository

repo = PostgresTelephonyRepository("{runtime_uri}")
VoiceSecurityValidator.set_durable_telephony_repo(repo)

ok, err = VoiceSecurityValidator.validate_webhook_timestamp_and_replay(
    identifier="{event_id}",
    timestamp={ts},
    tenant_id="{tenant_id}",
    carrier="twilio",
)
if ok is False and "REPLAY_ATTACK_DETECTED" in err:
    sys.exit(0)  # Replay successfully blocked
else:
    sys.exit(1)  # Failed to block replay
"""
    env = dict(os.environ, PYTHONPATH="poc/voice-agent:.")
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"Subprocess replay attack was not blocked: {result.stdout} {result.stderr}"


# ---------------------------------------------------------------------------
# Test 7: Twilio Signature Validation Behind Reverse Proxy
# ---------------------------------------------------------------------------
@pytest.mark.unit
def test_twilio_signature_reverse_proxy_forwarded_headers():
    """
    Validates Twilio HMAC-SHA1 signature validation behind reverse proxies / API gateways:
    1. Reverse proxy receives request on https://api.nexusplatform.io/api/v1/telephony/webhook.
    2. Proxy forwards to local container at http://127.0.0.1:8080/api/v1/telephony/webhook with:
       X-Forwarded-Proto: https
       X-Forwarded-Host: api.nexusplatform.io
       X-Forwarded-Port: 443
    3. Handler reconstructs canonical public URL.
    4. Signature validated against public URL succeeds; internal proxy URL fails.
    """
    auth_token = "twilio_auth_token_secret_test_32ch"
    validator = TwilioRequestValidator(auth_token)

    public_proto = "https"
    public_host = "api.nexusplatform.io"
    path = "/api/v1/telephony/twilio/incoming"
    public_url = f"{public_proto}://{public_host}{path}"
    internal_proxy_url = f"http://127.0.0.1:8080{path}"

    post_params = {
        "CallSid": f"CA_{time.time()}_revproxy",
        "From": "+14155552671",
        "To": "+18005550199",
        "CallerName": "Alice & Bob Corp / Support",
        "Digits": "1234#",
    }

    # Twilio generates signature against the public-facing URL
    expected_signature = validator.compute_signature(public_url, post_params)

    # 1. Validating against internal URL fails
    assert validator.validate(internal_proxy_url, post_params, expected_signature) is False

    # 2. Simulated reverse-proxy reconstruction logic
    headers = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "api.nexusplatform.io",
        "X-Forwarded-Port": "443",
    }
    reconstructed_url = f"{headers['X-Forwarded-Proto']}://{headers['X-Forwarded-Host']}{path}"
    assert reconstructed_url == public_url
    assert validator.validate(reconstructed_url, post_params, expected_signature) is True

    # 3. VoiceSecurityValidator with trusted proxy IP succeeds (with server-resolved tenant_id)
    trusted_proxy_ips = ["127.0.0.1", "10.0.0.1"]
    ok_trusted = VoiceSecurityValidator.validate_twilio_signature(
        url=internal_proxy_url,
        post_data=post_params,
        signature=expected_signature,
        auth_token=auth_token,
        tenant_id="tenant-proxy-test",
        headers=headers,
        client_ip="127.0.0.1",
        trusted_proxies=trusted_proxy_ips,
    )
    assert ok_trusted is True

    # 4. Untrusted client IP sending spoofed headers is strictly ignored and rejected
    ok_untrusted = VoiceSecurityValidator.validate_twilio_signature(
        url=internal_proxy_url,
        post_data=post_params,
        signature=expected_signature,
        auth_token=auth_token,
        tenant_id="tenant-proxy-test",
        headers=headers,
        client_ip="203.0.113.55",  # Untrusted external client attempting header spoofing
        trusted_proxies=trusted_proxy_ips,
    )
    assert ok_untrusted is False


# ---------------------------------------------------------------------------
# Test 8: Telephony Cross-Tenant Isolation under PostgreSQL RLS
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_telephony_cross_tenant_isolation_under_rls():
    """
    Validates that PostgreSQL Row-Level Security strictly isolates all telephony tables:
    1. Tenant A acquires lock, records idempotency dispatch, and saves a call session.
    2. Tenant B cannot see Tenant A's call session, locks, or idempotency records.
    3. Tenant B can dial the same number under its own isolated tenant context.
    4. Direct query as unprivileged nexus_app without tenant context returns 0 rows.
    """
    if psycopg is None:
        pytest.skip("psycopg is not installed")

    from src.telephony.base import CallSessionInfo, CallDirection, CallStatus

    repo = PostgresTelephonyRepository(_runtime_pg_uri())
    tenant_a = f"tenant_tele_a_{int(time.time() * 1000)}"
    tenant_b = f"tenant_tele_b_{int(time.time() * 1000)}"
    shared_recipient = "+15550009999"
    call_sid_a = f"CA_a_{int(time.time() * 1000)}"

    # Tenant A acquires lock and creates session
    ok_lock_a, _ = repo.acquire_recipient_lock(tenant_a, shared_recipient, f"key_a_{call_sid_a}")
    assert ok_lock_a is True

    session_a = CallSessionInfo(
        call_sid=call_sid_a,
        carrier="twilio",
        from_number="+15551112222",
        to_number=shared_recipient,
        direction=CallDirection.OUTBOUND,
        status=CallStatus.IN_PROGRESS,
        tenant_id=tenant_a,
        agent_id="agent_alpha",
        started_at=time.time(),
        custom_metadata={"sensitive_client_id": "client_secret_123"},
    )
    repo.save_call_session(session_a)

    # Tenant B tries to read Tenant A's call session -> must be None
    assert repo.get_call_session(tenant_b, call_sid_a) is None

    # Tenant A reads its own session -> must be present
    read_a = repo.get_call_session(tenant_a, call_sid_a)
    assert read_a is not None
    assert read_a.custom_metadata["sensitive_client_id"] == "client_secret_123"

    # Tenant B can acquire lock on the same recipient without collision
    ok_lock_b, _ = repo.acquire_recipient_lock(tenant_b, shared_recipient, f"key_b_{call_sid_a}")
    assert ok_lock_b is True

    # Direct query under nexus_app without tenant context returns 0 rows
    with repo._get_connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                # Connection is directly authenticated as nexus_app; no app.current_tenant_id set
                cur.execute("SELECT current_user, session_user;")
                row = cur.fetchone()
                u_curr = row["current_user"] if isinstance(row, dict) else row[0]
                u_sess = row["session_user"] if isinstance(row, dict) else row[1]
                assert u_curr == "nexus_app"
                assert u_sess == "nexus_app"
                cur.execute("SELECT * FROM telephony_call_sessions WHERE call_sid = %s;", (call_sid_a,))
                assert cur.fetchall() == []
                cur.execute("SELECT * FROM telephony_recipient_locks WHERE recipient_number = %s;", (shared_recipient,))
                assert cur.fetchall() == []

    repo.close()

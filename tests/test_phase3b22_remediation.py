"""
Phase 3B.2.2 Targeted Remediation & Security Verification Suite.

Covers all findings C1, C2, C3, H1, H2 (honest test scope), and H3:
- C1 / P0.1: Control-plane bootstrap injects configured real STT/TTS factories
             (DeepgramSTT / CartesiaTTS) and prohibits MockSTT/MockTTS or omitted
             speech engines in strict mode across both bootstrap and CarrierMediaSessionRunner.
- C2 / P0.2: /api/readiness performs a bounded active LiveKit Twirp RoomService probe
             when livekit_health_checker is omitted; fails closed on unreachable/unauthorized SFU.
- C3 / P0.3: Strict mode cannot be downgraded via explicit strict_mode=False / strict_startup=False
             when NEXUS_ENV requires staging/production across server, KMS, or media runtime.
- H1 / P0.4: Durable atomic one-time WebSocket stream token consumption in PostgresTelephonyRepository,
             concurrent active session rejection before accept(), header-based auth support,
             and URL ?token= log/telemetry redaction.
- H3 / P0.5: Python 3.12 Linux hash-verified lockfile checks (>=1000 --hash=sha256: entries, zero py3.14/macOS).

Note on H2: Media session tests verify transport, framing, barge-in, strict factory rejection
of mocks, and non-mock BaseSTT/BaseTTS contract wiring locally without live Deepgram/Cartesia API calls.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional
import xml.etree.ElementTree as ET

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.config_schema import ConfigurationError, load_and_validate_runtime_config
from src.core.kms import KMSConfigurationError, LocalDevKMSProvider, build_kms_provider_from_env
from src.core.model_persistence import PostgresModelRepository
from src.core.observability import scrub_sensitive_string
from src.core.schema_migrations import apply_schema_migrations
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramSTT
from src.speech.factory import build_speech_engines, make_speech_factories
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.carrier_edge import CarrierMediaEdge, create_carrier_edge_app
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.telephony.persistence import PostgresTelephonyRepository
from src.telephony.twilio_validator import TwilioRequestValidator
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import (
    ControlPlaneDependencies,
    _QueryTokenRedactionFilter,
    _sign_stream_token,
    bootstrap_control_plane_dependencies,
    create_control_plane_app,
    probe_livekit_sfu,
)

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

ISO_TEST_DB = "nexus_phase3b2_test"
OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.nexus.invalid/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"


def _iso_urls():
    return (
        f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}",
    )


def _make_dev_kms():
    prev_nx = os.environ.pop("NEXUS_ENV", None)
    prev_ev = os.environ.pop("ENVIRONMENT", None)
    try:
        return LocalDevKMSProvider({"dev-kms-v1": secrets.token_bytes(32)})
    finally:
        if prev_nx is not None:
            os.environ["NEXUS_ENV"] = prev_nx
        if prev_ev is not None:
            os.environ["ENVIRONMENT"] = prev_ev


def _mock_oidc():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
    jwk_dict["kid"] = "kid-3b22"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"keys": [jwk_dict]}))
    resolver = JWKSKeyResolver(OIDC_JWKS_URL, http_client=httpx.Client(transport=transport))
    rev = InMemoryJTIRevocationStore()
    auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=resolver,
        audience=OIDC_AUDIENCE,
        allowed_algorithms=("RS256",),
        revocation_store=rev,
    )
    return auth, rev


def _seed_strict_env(monkeypatch, *, runtime_url: str, maint_url: str, livekit_url: str = "ws://127.0.0.1:1") -> None:
    env_vars = {
        "NEXUS_ENV": "staging",
        "NEXUS_BIND_HOST": "127.0.0.1",
        "NEXUS_PORT": "8080",
        "NEXUS_METRICS_PORT": "9090",
        "NEXUS_METRICS_AUTH_TOKEN": "metrics-secret-token-0123456789abcdef",
        "NEXUS_DB_RUNTIME_URL": runtime_url,
        "NEXUS_DB_MAINTENANCE_URL": maint_url,
        "NEXUS_REDIS_URL": "redis://:devpass@127.0.0.1:6379/0",
        "NEXUS_OIDC_ISSUER": OIDC_ISSUER,
        "NEXUS_OIDC_JWKS_URL": OIDC_JWKS_URL,
        "NEXUS_OIDC_AUDIENCE": OIDC_AUDIENCE,
        "NEXUS_OIDC_TENANT_CLAIM": "tenant_id",
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "RS256",
        "NEXUS_KMS_BACKEND": "oci_vault",
        "NEXUS_OCI_KMS_KEY_ID": "ocid1.key.oc1.phx.example001",
        "NEXUS_OCI_KMS_CRYPTO_ENDPOINT": "https://kms-crypto.example.oraclecloud.com",
        "NEXUS_OCI_KMS_MGMT_ENDPOINT": "https://kms-mgmt.example.oraclecloud.com",
        "NEXUS_OCI_KMS_AUTH_MODE": "instance_principal",
        "NEXUS_MODEL_EXECUTION_MODE": "LIVE_ONLY",
        "NEXUS_ALLOW_DIRECT_PROVIDER_FALLBACK": "false",
        "NEXUS_STREAM_TOKEN_SECRET": "stream-hmac-secret-at-least-32-bytes-long",
        "LIVEKIT_URL": livekit_url,
        "LIVEKIT_API_KEY": "lk_dev_key",
        "LIVEKIT_API_SECRET": "lk_dev_secret_long_enough_for_jwt_hs256",
        "NEXUS_STT_PROVIDER": "deepgram",
        "NEXUS_TTS_PROVIDER": "cartesia",
        "DEEPGRAM_API_KEY": "dg_test_key",
        "CARTESIA_API_KEY": "ct_test_key",
    }
    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)


class _NonMockStubSTT(BaseSTT):
    async def initialize(self) -> None:
        pass

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self) -> AsyncIterator[STTResult]:
        if False:
            yield STTResult(text="", is_final=True, confidence=1.0)

    async def close(self) -> None:
        pass


class _NonMockStubTTS(BaseTTS):
    async def initialize(self) -> None:
        pass

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        yield TTSAudioChunk(audio_bytes=b"\x00\x00" * 160, sample_rate=16000, is_final=True)

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.fixture(scope="module")
def isolated_pg_env_3b22():
    if psycopg is None:
        pytest.skip("psycopg not installed")
    runtime_url, admin_url, maint_url = _iso_urls()
    try:
        with psycopg.connect("host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres", autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (ISO_TEST_DB,))
                if not cur.fetchone():
                    cur.execute(f'CREATE DATABASE "{ISO_TEST_DB}";')
        apply_schema_migrations(admin_url)
        with psycopg.connect(admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    TRUNCATE TABLE
                        nexus_kek_rotation_jobs,
                        nexus_kek_versions,
                        model_usage_ledger,
                        model_tool_executions,
                        model_tenant_credentials,
                        model_tenant_keys,
                        telephony_tenant_credentials,
                        telephony_call_sessions,
                        telephony_idempotency_records,
                        telephony_recipient_locks,
                        telephony_webhook_events,
                        control_agents,
                        control_model_configs,
                        nexus_maintenance_audit_log
                    RESTART IDENTITY;
                    """
                )
        shared_kms = _make_dev_kms()
        kek_v1 = secrets.token_bytes(32)
        w_kek_v1 = shared_kms.wrap_key(kek_v1).wrapped_key
        seed_repo = PostgresModelRepository(
            runtime_url,
            master_kek=kek_v1,
            kek_version="v1",
            kms_provider=shared_kms,
            wrapped_master_kek=w_kek_v1,
            maintenance_pg_uri=maint_url,
            bootstrap_keks_from_db=False,
        )
        seed_repo.register_kek_version(
            "v1",
            "local_dev",
            shared_kms.default_key_id,
            w_kek_v1,
            status="ACTIVE",
            maintenance_uri=maint_url,
        )
        seed_repo.close()
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL {ISO_TEST_DB} unavailable: {exc}")
    return runtime_url, admin_url, maint_url, shared_kms


# ---------------------------------------------------------------------------
# C1 / P0.1: Real STT/TTS Factories in Bootstrap & Strict Mock Prohibition
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_c1_bootstrap_populates_real_speech_factories_and_blocks_mock_substitution(monkeypatch, isolated_pg_env_3b22):
    runtime_url, _, maint_url, kms = isolated_pg_env_3b22
    _seed_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maint_url)
    auth, rev = _mock_oidc()

    deps = bootstrap_control_plane_dependencies(
        kms_provider=kms,
        revocation_store=rev,
        authenticator=auth,
        livekit_health_checker=lambda: True,
        verify_health=True,
    )
    try:
        assert deps.stt_factory is not None
        assert deps.tts_factory is not None
        assert isinstance(deps.stt_factory(), DeepgramSTT)
        assert isinstance(deps.tts_factory(), CartesiaTTS)

        # Injected mock factory must fail closed in strict mode
        with pytest.raises(ConfigurationError, match="MockSTT/MockTTS"):
            bootstrap_control_plane_dependencies(
                kms_provider=kms,
                revocation_store=rev,
                authenticator=auth,
                stt_factory=lambda: MockSTT(),
                tts_factory=lambda: _NonMockStubTTS(),
                verify_health=True,
            )
    finally:
        deps.model_repo.close()
        deps.telephony_repo.close()

    # CarrierMediaSessionRunner rejects None and MockSTT/MockTTS in strict mode
    async def _noop_send(_msg: str) -> None:
        pass

    with pytest.raises(ConfigurationError, match="Real STT and TTS engines"):
        CarrierMediaSessionRunner(
            carrier="twilio",
            tenant_id="tenant-c1",
            agent_id="ag-1",
            call_sid="CA_C1_NONE",
            websocket_sender=_noop_send,
            strict_mode=True,
        )
    with pytest.raises(ConfigurationError, match="MockSTT and MockTTS"):
        CarrierMediaSessionRunner(
            carrier="twilio",
            tenant_id="tenant-c1",
            agent_id="ag-1",
            call_sid="CA_C1_MOCK",
            websocket_sender=_noop_send,
            stt=MockSTT(),
            tts=MockTTS(),
            strict_mode=True,
        )

    # Non-mock BaseSTT/BaseTTS accepted cleanly in strict mode
    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-c1",
        agent_id="ag-1",
        call_sid="CA_C1_OK",
        websocket_sender=_noop_send,
        stt=_NonMockStubSTT(),
        tts=_NonMockStubTTS(),
        strict_mode=True,
    )
    assert isinstance(runner.agent.session.stt, _NonMockStubSTT)
    assert isinstance(runner.agent.session.tts, _NonMockStubTTS)


# ---------------------------------------------------------------------------
# C2 / P0.2: Bounded Active LiveKit Readiness Probe (No Fake Configured-Only Ready)
# ---------------------------------------------------------------------------

def test_c2_livekit_readiness_actively_probes_twirp_endpoint_and_fails_when_unreachable(monkeypatch, isolated_pg_env_3b22):
    runtime_url, _, maint_url, kms = isolated_pg_env_3b22
    # Start with unreachable LiveKit port and NO livekit_health_checker override
    _seed_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maint_url, livekit_url="ws://127.0.0.1:1")
    auth, rev = _mock_oidc()

    deps = bootstrap_control_plane_dependencies(
        kms_provider=kms,
        revocation_store=rev,
        authenticator=auth,
        verify_health=True,
    )
    app = create_control_plane_app(deps=deps, enable_dev_simulation=False, mount_static_ui=False)
    client = TestClient(app)

    try:
        # Must return 503 when LiveKit SFU is unreachable (even though URL + credentials are formatted cleanly!)
        r_down = client.get("/api/readiness")
        assert r_down.status_code == 503
        assert r_down.json()["livekit_ready"] is False

        # Spin up a local ephemeral HTTP server simulating LiveKit Twirp RoomService
        lk_state = {"status": 401, "saw_bearer": False}

        class _FakeTwirpHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                req_len = int(self.headers.get("Content-Length", "0") or "0")
                if req_len > 0:
                    self.rfile.read(req_len)
                body = b"{}"
                if self.path == "/twirp/livekit.RoomService/ListRooms":
                    auth_h = self.headers.get("Authorization", "")
                    if auth_h.startswith("Bearer "):
                        tok = auth_h[7:].strip()
                        decoded = jwt.decode(
                            tok,
                            os.environ["LIVEKIT_API_SECRET"],
                            algorithms=["HS256"],
                            options={"verify_aud": False},
                        )
                        if decoded.get("iss") == os.environ["LIVEKIT_API_KEY"] and decoded.get("video", {}).get("roomList") is True:
                            lk_state["saw_bearer"] = True
                    self.send_response(lk_state["status"])
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def log_message(self, format, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _FakeTwirpHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            host, port = srv.server_address
            monkeypatch.setenv("LIVEKIT_URL", f"ws://{host}:{port}")

            # 401 unauthorized -> 503 unready
            r_unauth = client.get("/api/readiness")
            assert r_unauth.status_code == 503
            assert r_unauth.json()["livekit_ready"] is False
            assert lk_state["saw_bearer"] is True

            # 200 OK -> 200 ready
            lk_state["status"] = 200
            r_ready = client.get("/api/readiness")
            assert r_ready.status_code == 200, f"Unexpected unready payload: {r_ready.json()}"
            assert r_ready.json()["livekit_ready"] is True
            assert r_ready.json()["speech_engines_ready"] is True
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        deps.model_repo.close()
        deps.telephony_repo.close()

    assert probe_livekit_sfu("http://127.0.0.1:1", "k", "s" * 32, timeout_sec=0.3) is False


# ---------------------------------------------------------------------------
# C3 / P0.3: Strict-Mode Cannot Be Downgraded In Strict Environments
# ---------------------------------------------------------------------------

def test_c3_strict_mode_downgrade_blocked_across_all_entrypoints(monkeypatch, isolated_pg_env_3b22):
    runtime_url, _, maint_url, _ = isolated_pg_env_3b22
    # Build dev deps BEFORE entering strict environment
    monkeypatch.setenv("NEXUS_ENV", "development")
    dev_deps = ControlPlaneDependencies(strict_mode=False)

    # Now switch to strict staging environment
    _seed_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maint_url)

    with pytest.raises(ConfigurationError, match="Cannot downgrade strict_mode=False"):
        bootstrap_control_plane_dependencies(strict_mode=False)

    with pytest.raises(ConfigurationError, match="Cannot downgrade strict_startup=False"):
        create_control_plane_app(strict_startup=False)

    with pytest.raises(ConfigurationError, match="Cannot downgrade strict_mode=False"):
        ControlPlaneDependencies(strict_mode=False)

    with pytest.raises(ConfigurationError, match="non-strict ControlPlaneDependencies"):
        create_control_plane_app(deps=dev_deps, mount_static_ui=False)

    with pytest.raises(KMSConfigurationError, match="Cannot downgrade strict_mode=False"):
        build_kms_provider_from_env(strict_mode=False)

    async def _noop(_s: str) -> None:
        pass

    with pytest.raises(ConfigurationError, match="Cannot downgrade strict_mode=False"):
        CarrierMediaSessionRunner(
            carrier="twilio",
            tenant_id="tenant-c3",
            agent_id="ag-1",
            call_sid="CA_C3_1",
            websocket_sender=_noop,
            stt=_NonMockStubSTT(),
            tts=_NonMockStubTTS(),
            strict_mode=False,
        )


# ---------------------------------------------------------------------------
# H1 / P0.4: Durable One-Time Stream Tokens, Duplicate Rejection, Headers & Log Scrubbing
# ---------------------------------------------------------------------------

def _twilio_sig(url: str, params: Dict[str, Any], secret: str) -> str:
    msg = url + "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    digest = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("utf-8")


def test_h1_durable_one_time_stream_token_concurrent_rejection_header_auth_and_redaction(isolated_pg_env_3b22):
    runtime_url, _, maint_url, kms = isolated_pg_env_3b22
    auth, rev = _mock_oidc()
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url)
    try:
        tw_secret = "tw-h1-secret-9999"

        def resolver(carrier: str, destination: str, _payload: Dict[str, Any]):
            if carrier == "twilio" and destination == "+18005550177":
                return {
                    "tenant_id": "tenant-h1-a",
                    "agent_id": "ag-h1",
                    "account_sid": "AC_H1",
                    "auth_token": tw_secret,
                    "caller_id": "+18005550177",
                }
            return None

        stream_secret = "stream-h1-secret-at-least-32-chars-long"
        deps = ControlPlaneDependencies(
            authenticator=auth,
            telephony_repo=t_repo,
            revocation_store=rev,
            trusted_proxies=TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",)),
            carrier_route_resolver=resolver,
            stream_token_secret=stream_secret,
            carrier_edge_public_url="wss://edge.h1.example",
            carrier_edge_auth_secret=stream_secret,
            stt_factory=lambda: _NonMockStubSTT(),
            tts_factory=lambda: _NonMockStubTTS(),
        )
        app = create_control_plane_app(deps=deps, mount_static_ui=False)
        client = TestClient(app)

        edge1 = CarrierMediaEdge(
            repo=t_repo,
            edge_node_id="carrier-edge-1",
            edge_auth_secret=stream_secret,
            control_secret="ctrl-h1-secret-at-least-32-chars!!",
            expected_account_sid="AC_H1",
            twilio_auth_token=tw_secret,
        )
        edge_client1 = TestClient(create_carrier_edge_app(edge1))

        call_sid = f"CA_H1_{uuid.uuid4().hex[:8]}"
        tw_params = {"CallSid": call_sid, "AccountSid": "AC_H1", "From": "+14155550111", "To": "+18005550177"}
        sig = _twilio_sig("http://testserver/webhooks/twilio/voice", tw_params, tw_secret)
        resp = client.post("/webhooks/twilio/voice", data=tw_params, headers={"X-Twilio-Signature": sig})
        assert resp.status_code == 200
        root = ET.fromstring(resp.text)
        stream_el = root.find("./Connect/Stream")
        assert stream_el is not None and "?" not in stream_el.attrib["url"]
        params_map = {p.attrib["name"]: p.attrib["value"] for p in stream_el.findall("./Parameter")}
        tok1 = params_map["nexus_cap"]

        # Legacy worker route stays disabled by default
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/streams/twilio/{call_sid}?token=invalid"):
                pass

        edge_url = f"ws://testserver/edge/v1/carrier/twilio/{call_sid}"
        edge_sig = TwilioRequestValidator(tw_secret).compute_signature(edge_url, None)

        # 1. Valid capability authenticates on edge1; concurrent duplicate socket is rejected
        with edge_client1.websocket_connect(
            f"/edge/v1/carrier/twilio/{call_sid}",
            headers={"X-Twilio-Signature": edge_sig},
        ) as ws:
            ws.send_text(json.dumps({"event": "connected"}))
            assert ws.receive_json()["event"] == "connected"
            ws.send_text(json.dumps({
                "event": "start",
                "streamSid": "MZ_H1",
                "start": {"streamSid": "MZ_H1", "accountSid": "AC_H1", "callSid": call_sid, "customParameters": params_map},
            }))
            assert ws.receive_json()["event"] == "start"

            # Concurrent second connection for SAME active session is rejected
            with pytest.raises(Exception):
                with edge_client1.websocket_connect(
                    f"/edge/v1/carrier/twilio/{call_sid}",
                    headers={"X-Twilio-Signature": edge_sig},
                ) as ws_dup:
                    ws_dup.send_text(json.dumps({"event": "connected"})); ws_dup.receive_json()
                    ws_dup.send_text(json.dumps({
                        "event": "start",
                        "streamSid": "MZ_H1_2",
                        "start": {"streamSid": "MZ_H1_2", "accountSid": "AC_H1", "callSid": call_sid, "customParameters": params_map},
                    }))
                    ws_dup.receive_json()

        # 2. Replay of tok1 AFTER disconnect is rejected durably by Postgres consume_edge_authorization()
        with pytest.raises(Exception):
            with edge_client1.websocket_connect(
                f"/edge/v1/carrier/twilio/{call_sid}",
                headers={"X-Twilio-Signature": edge_sig},
            ) as ws_rep1:
                ws_rep1.send_text(json.dumps({"event": "connected"})); ws_rep1.receive_json()
                ws_rep1.send_text(json.dumps({
                    "event": "start",
                    "streamSid": "MZ_H1",
                    "start": {"streamSid": "MZ_H1", "accountSid": "AC_H1", "callSid": call_sid, "customParameters": params_map},
                }))
                ws_rep1.receive_json()

        # Verify another repo instance pointing to the same Postgres DB also rejects tok1 replay (cross-replica!)
        t_repo2 = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url)
        try:
            edge2 = CarrierMediaEdge(
                repo=t_repo2,
                edge_node_id="carrier-edge-1",
                edge_auth_secret=stream_secret,
                control_secret="ctrl-h1-secret-at-least-32-chars!!",
                expected_account_sid="AC_H1",
                twilio_auth_token=tw_secret,
            )
            edge_client2 = TestClient(create_carrier_edge_app(edge2))
            with pytest.raises(Exception):
                with edge_client2.websocket_connect(
                    f"/edge/v1/carrier/twilio/{call_sid}",
                    headers={"X-Twilio-Signature": edge_sig},
                ) as ws_rep2:
                    ws_rep2.send_text(json.dumps({"event": "connected"})); ws_rep2.receive_json()
                    ws_rep2.send_text(json.dumps({
                        "event": "start",
                        "streamSid": "MZ_H1",
                        "start": {"streamSid": "MZ_H1", "accountSid": "AC_H1", "callSid": call_sid, "customParameters": params_map},
                    }))
                    ws_rep2.receive_json()

            # 3. Query-string capability token on edge endpoint is strictly rejected!
            with pytest.raises(Exception):
                with edge_client2.websocket_connect(
                    f"/edge/v1/carrier/twilio/{call_sid}?nexus_cap={tok1}",
                    headers={"X-Twilio-Signature": edge_sig},
                ):
                    pass
        finally:
            t_repo2.close()

        # 4. Log & string scrubbing redacts query parameter tokens cleanly
        raw_log = f'GET /ws/streams/twilio/{call_sid}?token={tok1}&foo=bar 101'
        scrubbed = scrub_sensitive_string(raw_log)
        assert tok1 not in scrubbed
        assert "token=[REDACTED_TOKEN]" in scrubbed
        assert "foo=bar" in scrubbed

        rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '127.0.0.1 - "GET /ws/streams/twilio/CA1?token=%s HTTP/1.1" 101', ("secret.tok.1.2.sig",), None)
        _QueryTokenRedactionFilter().filter(rec)
        assert "secret.tok.1.2.sig" not in rec.getMessage()
        assert "token=[REDACTED_TOKEN]" in rec.getMessage()
    finally:
        t_repo.close()


# ---------------------------------------------------------------------------
# H3 / P0.5: Python 3.12 Linux Hash-Verified Lockfile Validation
# ---------------------------------------------------------------------------

def test_h3_requirements_lock_has_py312_linux_sha256_hashes():
    lock_path = Path(__file__).resolve().parents[1] / "poc" / "voice-agent" / "requirements.lock"
    content = lock_path.read_text(encoding="utf-8")
    assert "Python 3.12 Linux" in content
    assert "macOS" not in content
    assert "Python 3.14" not in content
    hash_count = content.count("--hash=sha256:")
    assert hash_count >= 1000, f"Expected >=1000 sha256 wheel hashes, found {hash_count}"

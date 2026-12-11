"""EDGE-GAP-1 wiring tests: client sequencer, transport adapter, token issuance.

All channels are faked/in-process. These prove the producer->edge contract
locally; they do NOT prove live carrier delivery.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List

import jwt
import pytest
from fastapi.testclient import TestClient

from src.core.auth import PrincipalAuthenticator
from src.telephony.carrier_edge import (
    EdgeAuthorizationError,
    issue_edge_internal_worker_token,
    verify_edge_authorization_token,
)
from src.telephony.codecs import MuLawCodec
from src.telephony.edge_worker_client import EdgeInternalTransport, EdgeInternalWorkerClient
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.web.server import ControlPlaneDependencies, create_control_plane_app

EDGE_SECRET = "d63-edge-secret-material-32chars!!"
SIGNING_SECRET = "d63-signing-key-material-32-bytes!!"


class _FakeClientWS:
    def __init__(self) -> None:
        self.sent: List[str] = []
        self.closed = False
        self._q: asyncio.Queue[Any] = asyncio.Queue()

    async def send(self, data: str) -> None:
        self.sent.append(data)

    def feed(self, item: Any) -> None:
        self._q.put_nowait(item)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        while True:
            item = await self._q.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        self.closed = True
        self._q.put_nowait(None)

    def frames(self) -> List[Dict[str, Any]]:
        out = []
        for raw in self.sent:
            try:
                out.append(json.loads(raw))
            except Exception:
                pass
        return out


class _StubEdgeRepo:
    def __init__(self) -> None:
        self.recorded_nonces: set = set()

    def validate_edge_session(self, tenant_id, carrier, call_sid, **kw):
        if (
            tenant_id == "tenant-edge" and kw.get("edge_session_id") == "edge-sess-1"
            and kw.get("worker_id") == "worker-1" and int(kw.get("expected_generation") or 0) == 3
        ):
            return True, None
        return False, "stub mismatch"

    def get_stream_reservation(self, tenant_id, carrier, call_sid):
        return SimpleNamespace(
            owner_id="worker-1", fencing_generation=3,
            takeover_state="ACTIVE_NEW",
        )

    def record_edge_authorization(self, tenant_id, nonce, **kw):
        self.recorded_nonces.add(nonce)
        return True, None


def _mint_token(secret: str = EDGE_SECRET, **overrides: Any) -> str:
    repo = _StubEdgeRepo()
    kw: Dict[str, Any] = dict(
        secret=secret, tenant_id="tenant-edge", carrier="twilio",
        call_sid="CA_EDGE_1", edge_session_id="edge-sess-1",
        worker_id="worker-1", fencing_generation=3,
    )
    kw.update(overrides)
    token, _claims = issue_edge_internal_worker_token(repo, **kw)
    return token


# ---------------------------------------------------------------------------
# D3: single client sequencer across control + audio frames
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_single_sequencer_and_binding() -> None:
    fake = _FakeClientWS()
    client = EdgeInternalWorkerClient(
        "ws://edge.internal/edge/v1/internal/stream", "worker-1", ws=fake,
        tenant_id="tenant-edge", carrier="twilio", call_sid="CA_EDGE_1",
        edge_session_id="edge-sess-1", generation=3,
    )
    await client.connect()
    await client.send_control(json.dumps({"msg_type": "consent_gate", "seq": 999, "disclosure_satisfied": True}))
    await client.send_audio(b"\x01\x00" * 160, 16000)
    await client.send_control(json.dumps({"msg_type": "ping"}))
    frames = fake.frames()
    assert [f["seq"] for f in frames] == [1, 2, 3], "caller-supplied seq must be overwritten by the single client sequencer"
    for f in frames:
        assert f["tenant_id"] == "tenant-edge"
        assert f["call_sid"] == "CA_EDGE_1"
        assert f["edge_session_id"] == "edge-sess-1"
        assert f["generation"] == 3
    await client.close()


# ---------------------------------------------------------------------------
# D2: transport adapter translation (Twilio mu-law + Exotel PCM) and inbound attach
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transport_translates_twilio_and_exotel_media() -> None:
    fake = _FakeClientWS()
    client = EdgeInternalWorkerClient(
        "ws://edge.internal/edge/v1/internal/stream", "worker-1", ws=fake,
        tenant_id="tenant-edge", call_sid="CA_EDGE_1",
        edge_session_id="edge-sess-1", generation=3,
    )
    await client.connect()

    tw = EdgeInternalTransport(client, carrier="twilio", target_sample_rate=8000, edge_sample_rate=16000)
    pcm8k = b"\x10\x00" * 160
    mulaw_b64 = base64.b64encode(MuLawCodec.pcm16_to_mulaw(pcm8k)).decode()
    await tw.send_carrier_text(json.dumps({"event": "media", "media": {"payload": mulaw_b64}}))
    frames = fake.frames()
    assert len(frames) == 1 and frames[0]["msg_type"] == "audio" and frames[0]["seq"] == 1
    assert frames[0]["sample_rate"] == 16000
    decoded = base64.b64decode(frames[0]["payload_b64"])
    assert abs(len(decoded) - len(pcm8k) * 2) <= 4, "8k mu-law decoded+resampled to 16k PCM"

    exo = EdgeInternalTransport(client, carrier="exotel", target_sample_rate=16000, edge_sample_rate=16000)
    pcm16 = b"\x20\x00" * 160
    await exo.send_carrier_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(pcm16).decode()}}))
    frames = fake.frames()
    assert frames[-1]["seq"] == 2
    assert base64.b64decode(frames[-1]["payload_b64"]) == pcm16

    # Direct-path ack payloads are dropped (edge originates carrier acks itself).
    await exo.send_carrier_text(json.dumps({"ack": "ok", "event": "start"}))
    assert exo.dropped_control_payloads == 1
    assert len(fake.frames()) == 2
    await client.close()


@pytest.mark.asyncio
async def test_transport_attach_resamples_inbound_to_runner() -> None:
    fake = _FakeClientWS()
    client = EdgeInternalWorkerClient("ws://edge.internal/x", "worker-1", ws=fake)
    await client.connect()
    received: List[bytes] = []

    class _FakeRunner:
        target_sample_rate = 8000

        def _on_inbound_pcm16(self, pcm: bytes) -> None:
            received.append(pcm)

        def _on_stop_signal(self) -> None:
            received.append(b"STOP")

    transport = EdgeInternalTransport(client, carrier="exotel", target_sample_rate=8000, edge_sample_rate=16000)
    transport.attach(_FakeRunner())
    fake.feed(json.dumps({
        "msg_type": "audio", "sample_rate": 16000,
        "payload_b64": base64.b64encode(b"\x01\x00" * 320).decode(),
    }))
    for _ in range(50):
        if received:
            break
        await asyncio.sleep(0.02)
    assert received and abs(len(received[0]) - 320) <= 4, "16k edge audio resampled to runner 8k target (320 bytes)"
    await client.close()


# ---------------------------------------------------------------------------
# D2/D3 integration: runner in edge topology over a fake internal channel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_edge_topology_disclosure_and_consent_over_client() -> None:
    fake = _FakeClientWS()
    client = EdgeInternalWorkerClient(
        "ws://edge.internal/edge/v1/internal/stream", "worker-1", ws=fake,
        tenant_id="tenant-edge", carrier="exotel", call_sid="CA_EDGE_RUNNER",
        edge_session_id="edge-sess-1", generation=3,
    )
    transport = EdgeInternalTransport(client, carrier="exotel", target_sample_rate=16000, edge_sample_rate=16000)
    runner = CarrierMediaSessionRunner(
        carrier="exotel",
        tenant_id="tenant-edge",
        agent_id="agent-edge",
        call_sid="CA_EDGE_RUNNER",
        websocket_sender=transport.send_carrier_text,
        recording_consent_granted=True,
        fencing_generation=3,
        edge_session_id="edge-sess-1",
        edge_control_sender=client,
        handler_override=transport.handler,
    )
    transport.attach(runner)
    await client.connect()
    await runner.start()
    try:
        assert runner.agent.session.disclosure_satisfied is True
        frames = fake.frames()
        seqs = [f["seq"] for f in frames]
        assert seqs == list(range(1, len(seqs) + 1)), "all internal frames share one monotonic client sequence"
        consent = [f for f in frames if f.get("msg_type") == "consent_gate"]
        assert consent and consent[-1]["disclosure_satisfied"] is True
        assert consent[-1]["tenant_id"] == "tenant-edge" and consent[-1]["call_sid"] == "CA_EDGE_RUNNER"
        audio = [f for f in frames if f.get("msg_type") == "audio"]
        assert audio, "disclosure audio must egress as internal audio frames in edge topology"

        # Inbound: edge audio frame -> runner inbound queue -> forwarded count.
        fake.feed(json.dumps({
            "msg_type": "audio", "edge_session_id": "edge-sess-1", "generation": 3, "seq": 1,
            "sample_rate": 16000,
            "payload_b64": base64.b64encode(b"\x09\x00" * 320).decode(),
        }))
        for _ in range(50):
            if runner.inbound_frames_forwarded >= 1:
                break
            await asyncio.sleep(0.02)
        assert runner.inbound_frames_forwarded >= 1
    finally:
        await runner.close()
        await client.close()


# ---------------------------------------------------------------------------
# Review fixes: M-1 revocation resync, L-1 full-queue, L-3 inbound validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consent_revocation_resyncs_to_edge() -> None:
    fake = _FakeClientWS()
    client = EdgeInternalWorkerClient(
        "ws://edge.internal/edge/v1/internal/stream", "worker-1", ws=fake,
        tenant_id="tenant-edge", carrier="exotel", call_sid="CA_EDGE_REVOKE",
        edge_session_id="edge-sess-1", generation=3,
    )
    transport = EdgeInternalTransport(client, carrier="exotel", target_sample_rate=16000, edge_sample_rate=16000)
    runner = CarrierMediaSessionRunner(
        carrier="exotel", tenant_id="tenant-edge", agent_id="agent-edge",
        call_sid="CA_EDGE_REVOKE", websocket_sender=transport.send_carrier_text,
        recording_consent_granted=True, fencing_generation=3,
        edge_session_id="edge-sess-1", edge_control_sender=client,
        handler_override=transport.handler,
    )
    await client.connect()
    await runner.start()
    try:
        await runner.agent.session.revoke_recording_consent()
        consent_frames = [f for f in fake.frames() if f.get("msg_type") == "consent_gate"]
        assert consent_frames, "revocation must emit a fresh consent_gate sync to the edge"
        assert consent_frames[-1]["recording_consent_granted"] is False
        seqs = [f["seq"] for f in fake.frames()]
        assert seqs == list(range(1, len(seqs) + 1))
    finally:
        await runner.close()
        await client.close()


@pytest.mark.asyncio
async def test_enqueue_full_queue_returns_false_no_silent_eviction() -> None:
    async def _noop_sender(_payload: str) -> None:
        return None

    runner = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="tenant-edge", agent_id="agent-edge",
        call_sid="CA_EDGE_FULL", websocket_sender=_noop_sender,
        recording_consent_granted=True, max_queue_frames=2,
    )
    assert runner.enqueue_agent_audio(b"\x01\x00" * 80) is True
    assert runner.enqueue_agent_audio(b"\x02\x00" * 80) is True
    assert runner.enqueue_agent_audio(b"\x03\x00" * 80) is False
    assert runner.outbound_dropped_frames == 1
    assert len(runner._outbound_queue) == 2
    await runner.close()


@pytest.mark.asyncio
async def test_client_drops_misbound_and_replayed_inbound_frames() -> None:
    fake = _FakeClientWS()
    forwarded: List[bytes] = []
    client = EdgeInternalWorkerClient(
        "ws://edge.internal/x", "worker-1", ws=fake,
        edge_session_id="edge-sess-1", generation=3,
    )
    client.set_audio_callback(lambda pcm, rate: forwarded.append(pcm))
    await client.connect()
    # Wrong edge session -> dropped.
    fake.feed(json.dumps({
        "msg_type": "audio", "edge_session_id": "edge-other", "generation": 3, "seq": 1,
        "sample_rate": 16000, "payload_b64": base64.b64encode(b"\x01\x00" * 10).decode(),
    }))
    # Correct binding seq=1 -> forwarded; replay seq=1 -> dropped; seq=2 -> forwarded.
    good = {
        "msg_type": "audio", "edge_session_id": "edge-sess-1", "generation": 3,
        "sample_rate": 16000, "payload_b64": base64.b64encode(b"\x02\x00" * 10).decode(),
    }
    fake.feed(json.dumps({**good, "seq": 1}))
    fake.feed(json.dumps({**good, "seq": 1}))
    fake.feed(json.dumps({**good, "seq": 2}))
    await asyncio.sleep(0.15)
    assert len(forwarded) == 2
    assert client.malformed_frames == 2
    await client.close()


# ---------------------------------------------------------------------------
# D1: token issuance helper + control-plane endpoint
# ---------------------------------------------------------------------------


def test_issue_token_helper_binds_and_fails_closed() -> None:
    token = _mint_token()
    claims = verify_edge_authorization_token(secret=EDGE_SECRET, token=token)
    assert claims is not None
    assert claims.tenant_id == "tenant-edge" and claims.worker_id == "worker-1"
    assert claims.edge_session_id == "edge-sess-1" and claims.fencing_generation == 3
    with pytest.raises(EdgeAuthorizationError):
        _mint_token(worker_id="worker-other")
    with pytest.raises(EdgeAuthorizationError):
        _mint_token(fencing_generation=99)


def _principal_token(tenant_id: str, sub: str = "worker-1", perms=("edge:token:mint",)) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": sub, "tenant_id": tenant_id, "permissions": list(perms),
            "iat": now, "exp": now + 300, "jti": str(uuid.uuid4()),
            "iss": "nexus-test", "aud": "nexus-api",
        },
        SIGNING_SECRET,
        algorithm="HS256",
    )


def _make_app(secret: str | None = EDGE_SECRET):
    deps = ControlPlaneDependencies(
        authenticator=PrincipalAuthenticator(signing_key=SIGNING_SECRET, issuer="nexus-test", audience="nexus-api"),
        telephony_repo=_StubEdgeRepo(),
        carrier_edge_auth_secret=secret,
        carrier_edge_public_url="wss://edge.example.com",
        strict_mode=False,
    )
    return create_control_plane_app(deps=deps, mount_static_ui=False)


def test_edge_internal_token_endpoint_issues_for_bound_worker() -> None:
    app = _make_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_principal_token('tenant-edge')}"}
    resp = client.post(
        "/api/v1/edge/internal-token",
        json={
            "tenant_id": "tenant-edge", "carrier": "twilio", "call_sid": "CA_EDGE_1",
            "edge_session_id": "edge-sess-1", "worker_id": "worker-1", "fencing_generation": 3,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["internal_url"] == "wss://edge.example.com/edge/v1/internal/stream"
    assert body["generation"] == 3 and body["worker_id"] == "worker-1"
    claims = verify_edge_authorization_token(secret=EDGE_SECRET, token=body["token"])
    assert claims is not None and claims.edge_session_id == "edge-sess-1"
    assert EDGE_SECRET not in resp.text

    # Wrong worker for the reservation -> fail closed.
    bad = client.post(
        "/api/v1/edge/internal-token",
        json={
            "tenant_id": "tenant-edge", "carrier": "twilio", "call_sid": "CA_EDGE_1",
            "edge_session_id": "edge-sess-1", "worker_id": "worker-other", "fencing_generation": 3,
        },
        headers=headers,
    )
    assert bad.status_code == 403

    # Cross-tenant principal cannot mint for another tenant.
    other = client.post(
        "/api/v1/edge/internal-token",
        json={
            "tenant_id": "tenant-edge", "carrier": "twilio", "call_sid": "CA_EDGE_1",
            "edge_session_id": "edge-sess-1", "worker_id": "worker-1", "fencing_generation": 3,
        },
        headers={"Authorization": f"Bearer {_principal_token('tenant-other')}"},
    )
    assert other.status_code == 403

    # H-1: principal without edge:token:mint permission is rejected, and a
    # principal may only mint for itself (sub == worker_id).
    noperm = client.post(
        "/api/v1/edge/internal-token",
        json={
            "tenant_id": "tenant-edge", "carrier": "twilio", "call_sid": "CA_EDGE_1",
            "edge_session_id": "edge-sess-1", "worker_id": "worker-1", "fencing_generation": 3,
        },
        headers={"Authorization": f"Bearer {_principal_token('tenant-edge', perms=('voice:session:create',))}"},
    )
    assert noperm.status_code == 403
    impersonate = client.post(
        "/api/v1/edge/internal-token",
        json={
            "tenant_id": "tenant-edge", "carrier": "twilio", "call_sid": "CA_EDGE_1",
            "edge_session_id": "edge-sess-1", "worker_id": "worker-1", "fencing_generation": 3,
        },
        headers={"Authorization": f"Bearer {_principal_token('tenant-edge', sub='someone-else')}"},
    )
    assert impersonate.status_code == 403


def test_edge_internal_token_endpoint_uses_derived_secret_when_not_explicit() -> None:
    # ControlPlaneDependencies derives carrier_edge_auth_secret from the stream
    # token secret (or generates an ephemeral one in non-strict mode) when no
    # explicit edge secret is configured, so the endpoint's 503 branch is only
    # a defensive guard. Verify issued tokens verify against the derived secret.
    repo = _StubEdgeRepo()
    deps = ControlPlaneDependencies(
        authenticator=PrincipalAuthenticator(signing_key=SIGNING_SECRET, issuer="nexus-test", audience="nexus-api"),
        telephony_repo=repo,
        carrier_edge_auth_secret=None,
        stream_token_secret=SIGNING_SECRET,
        carrier_edge_public_url="wss://edge.example.com",
        strict_mode=False,
    )
    assert deps.carrier_edge_auth_secret == SIGNING_SECRET
    app = create_control_plane_app(deps=deps, mount_static_ui=False)
    client = TestClient(app)
    resp = client.post(
        "/api/v1/edge/internal-token",
        json={
            "tenant_id": "tenant-edge", "carrier": "twilio", "call_sid": "CA_EDGE_1",
            "edge_session_id": "edge-sess-1", "worker_id": "worker-1", "fencing_generation": 3,
        },
        headers={"Authorization": f"Bearer {_principal_token('tenant-edge')}"},
    )
    assert resp.status_code == 200, resp.text
    claims = verify_edge_authorization_token(secret=SIGNING_SECRET, token=resp.json()["token"])
    assert claims is not None and claims.worker_id == "worker-1"

"""
Stage 3D.13.1: DNS Resolution Binding & SSRF Transport Hardening Tests (Offline)
Uses deterministic mocked DNS and mocked socket/TLS transports (no real network calls).
"""

from __future__ import annotations

import io
import json
import socket
import ssl
import sys
from pathlib import Path
from typing import Any, List, Tuple

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.tools.n8n_bridge import (
    N8NWebhookSecurityError,
    N8NWorkflowBridge,
    resolve_and_validate_n8n_ips,
    sign_n8n_payload,
)

STRONG_SECRET = "stage3d131-n8n-webhook-secret-at-least-32-bytes!"


class _FakeSocket:
    def __init__(self, response_bytes: bytes):
        self._resp = response_bytes
        self.sent_data = bytearray()
        self.closed = False
        self.timeout_val = None

    def settimeout(self, t: Any) -> None:
        self.timeout_val = t

    def sendall(self, data: bytes) -> None:
        self.sent_data.extend(data)

    def makefile(self, mode: str, buffering: int = -1) -> io.BytesIO:
        return io.BytesIO(self._resp)

    def close(self) -> None:
        self.closed = True


class _FakeSSLContext:
    def __init__(self, *, fail_wrap: bool = False):
        self.sni_hosts: List[str] = []
        self.fail_wrap = fail_wrap

    def wrap_socket(self, sock: _FakeSocket, server_hostname: str = "") -> _FakeSocket:
        self.sni_hosts.append(server_hostname)
        if self.fail_wrap:
            raise ssl.SSLError("simulated cert verification failure")
        return sock


def test_01_ipv4_ipv6_mixed_empty_and_malformed_dns_validation():
    # Public IPv4 and IPv6 allowed
    assert resolve_and_validate_n8n_ips(
        "https://hooks.example.com/ok",
        require_https=True,
        dns_resolver=lambda h: ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"],
    ) == ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    # Prohibited / mixed / empty / malformed fail closed
    bad_answers = [
        ["127.0.0.1"],
        ["::1"],
        ["10.0.0.5"],
        ["fc00::1"],
        ["169.254.169.254"],
        ["fe80::1"],
        ["::ffff:169.254.169.254"],
        ["93.184.216.34", "169.254.169.254"],  # mixed public + IMDS
        ["93.184.216.34", "10.0.0.1"],  # mixed public + private
        [],  # empty
        ["not-an-ip"],  # malformed
    ]
    for ans in bad_answers:
        with pytest.raises(N8NWebhookSecurityError):
            resolve_and_validate_n8n_ips(
                "https://hooks.example.com/hook",
                require_https=True,
                dns_resolver=lambda h, a=ans: a,
            )


@pytest.mark.asyncio
async def test_02_dns_rebinding_pinning_sni_host_hmac_and_no_second_lookup(monkeypatch):
    # Ensure socket.getaddrinfo is NEVER called during dispatch
    def forbidden_getaddrinfo(*args, **kwargs):
        raise AssertionError("Unexpected second DNS lookup via socket.getaddrinfo!")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden_getaddrinfo)

    # DNS returns permitted IP at init and first resolve, then mutates to IMDS on any extra call
    dns_calls = {"n": 0}

    def rebinding_dns(host: str) -> List[str]:
        dns_calls["n"] += 1
        if dns_calls["n"] <= 2:
            return ["93.184.216.34"]
        return ["169.254.169.254"]

    connected_targets: List[Tuple[str, int]] = []
    http_resp = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 12\r\n\r\n{\"ok\": true}"
    fake_sock = _FakeSocket(http_resp)
    fake_ssl = _FakeSSLContext()

    def mock_connector(addr: Tuple[str, int], timeout: Any, source_address: Any) -> _FakeSocket:
        connected_targets.append(addr)
        return fake_sock

    bridge = N8NWorkflowBridge(
        webhook_url="https://hooks.example.com/webhook/act?env=prod",
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=STRONG_SECRET,
        dns_resolver=rebinding_dns,
        socket_connector=mock_connector,
        ssl_context=fake_ssl,  # type: ignore[arg-type]
    )

    res = await bridge._execute_with_retry(
        action_name="sync_crm",
        payload={"lead_id": "L-1"},
        session_id="sess-3d131",
        tenant_id="tenant-3d131",
        agent_id="ag-3d131",
        idempotency_key="idem-3d131",
    )

    assert res == {"ok": True}
    assert connected_targets == [("93.184.216.34", 443)]
    assert fake_ssl.sni_hosts == ["hooks.example.com"]

    raw_wire = bytes(fake_sock.sent_data).decode("utf-8")
    assert "POST /webhook/act?env=prod HTTP/1.1" in raw_wire
    assert "Host: hooks.example.com" in raw_wire
    assert "X-Idempotency-Key: idem-3d131" in raw_wire
    assert "X-Nexus-Signature: sha256=" in raw_wire

    # Verify default SSLContext uses strict cert + hostname verification
    default_ctx = ssl.create_default_context()
    assert default_ctx.check_hostname is True
    assert default_ctx.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.asyncio
async def test_03_multi_ip_fallback_redirect_block_and_socket_cleanup():
    # 1. Multiple validated IPs: first fails, falls back strictly to second validated IP
    attempts: List[Tuple[str, int]] = []
    http_resp = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 12\r\n\r\n{\"ok\": true}"
    fake_sock = _FakeSocket(http_resp)

    def fallback_connector(addr: Tuple[str, int], timeout: Any, source_address: Any) -> _FakeSocket:
        attempts.append(addr)
        if addr[0] == "93.184.216.34":
            raise ConnectionRefusedError("first ip down")
        return fake_sock

    bridge = N8NWorkflowBridge(
        webhook_url="https://hooks.example.com/hook",
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=STRONG_SECRET,
        dns_resolver=lambda h: ["93.184.216.34", "93.184.216.35"],
        socket_connector=fallback_connector,
        ssl_context=_FakeSSLContext(),  # type: ignore[arg-type]
    )
    res = await bridge._execute_with_retry(
        action_name="sync_crm",
        payload={},
        session_id="s1",
        tenant_id="t1",
        agent_id="a1",
    )
    assert res == {"ok": True}
    assert attempts == [("93.184.216.34", 443), ("93.184.216.35", 443)]

    # 2. HTTP 302 redirect is rejected without contacting redirect target
    redir_resp = b"HTTP/1.1 302 Found\r\nLocation: https://evil.internal/steal\r\nContent-Length: 0\r\n\r\n"
    redir_targets: List[Tuple[str, int]] = []

    def redir_connector(addr: Tuple[str, int], timeout: Any, source_address: Any) -> _FakeSocket:
        redir_targets.append(addr)
        return _FakeSocket(redir_resp)

    bridge_redir = N8NWorkflowBridge(
        webhook_url="https://hooks.example.com/hook",
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=STRONG_SECRET,
        dns_resolver=lambda h: ["93.184.216.34"],
        socket_connector=redir_connector,
        ssl_context=_FakeSSLContext(),  # type: ignore[arg-type]
    )
    res_redir = await bridge_redir._execute_with_retry(
        action_name="sync_crm",
        payload={},
        session_id="s2",
        tenant_id="t1",
        agent_id="a1",
    )
    assert res_redir["status"] == "failed"
    assert "redirect" in res_redir["error"].lower()
    assert redir_targets == [("93.184.216.34", 443)]

    # 3. Socket is closed cleanly if TLS handshake fails
    tls_fail_sock = _FakeSocket(b"")
    bridge_tls_fail = N8NWorkflowBridge(
        webhook_url="https://hooks.example.com/hook",
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=STRONG_SECRET,
        dns_resolver=lambda h: ["93.184.216.34"],
        socket_connector=lambda a, t, sa: tls_fail_sock,
        ssl_context=_FakeSSLContext(fail_wrap=True),  # type: ignore[arg-type]
    )
    res_tls = await bridge_tls_fail._execute_with_retry(
        action_name="sync_crm",
        payload={},
        session_id="s3",
        tenant_id="t1",
        agent_id="a1",
    )
    assert res_tls["status"] == "failed"
    assert tls_fail_sock.closed is True

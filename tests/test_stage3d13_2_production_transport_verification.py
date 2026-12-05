"""
Stage 3D.13.2: Production Transport Path Verification & Real Local Socket Tests (Offline)
Uses real local HTTP/HTTPS servers on 127.0.0.1 with locally generated test certificates.
Never contacts external or non-local destinations.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.tools.n8n_bridge import N8NWebhookSecurityError, N8NWorkflowBridge, sign_n8n_payload

STRONG_SECRET = "stage3d132-n8n-webhook-secret-at-least-32-bytes!"


def _generate_local_cert(tmp_path: Path, san_dns: str = "localhost") -> Tuple[Path, Path]:
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl CLI not available for local HTTPS test cert generation")
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cfg_path = tmp_path / "openssl.cnf"
    cfg_path.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_req\n"
        "prompt = no\n"
        "[dn]\n"
        f"CN = {san_dns}\n"
        "[v3_req]\n"
        f"subjectAltName = DNS:{san_dns}\n"
    )
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-config",
            str(cfg_path),
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


@pytest.mark.asyncio
async def test_01_real_local_http_redirect_block_and_timeout_bounds(monkeypatch):
    received: List[Dict[str, Any]] = []
    redir_target_hits = {"count": 0}

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            redir_target_hits["count"] += 1
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    class _MainHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
                self.end_headers()
                return
            if self.path.startswith("/slow"):
                time.sleep(0.4)
                return
            resp = b'{"ok": true, "via": "real-http"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, *args):
            pass

    target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = target_srv.server_address[1]
    main_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MainHandler)
    main_port = main_srv.server_address[1]

    t1 = threading.Thread(target=target_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=main_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()

    try:
        # Ensure socket.getaddrinfo is NEVER called for a hostname during dispatch (only IP-literal sockaddr conversion)
        orig_getaddrinfo = socket.getaddrinfo

        def no_hostname_getaddrinfo(host, *a, **kw):
            import ipaddress
            try:
                ipaddress.ip_address(str(host))
            except ValueError:
                raise AssertionError(f"Unexpected 2nd DNS lookup for hostname '{host}'!")
            return orig_getaddrinfo(host, *a, **kw)

        monkeypatch.setattr(socket, "getaddrinfo", no_hostname_getaddrinfo)

        connected_addrs: List[Tuple[str, int]] = []
        real_create_conn = socket.create_connection

        def recording_real_connector(addr, timeout=None, source_address=None):
            connected_addrs.append(addr)
            return real_create_conn(addr, timeout, source_address)

        bridge = N8NWorkflowBridge(
            webhook_url=f"http://localhost:{main_port}/webhook/act?x=1",
            mock_mode=False,
            strict_mode=False,
            allow_http_loopback=True,
            max_retries=0,
            timeout_seconds=1.5,
            signing_secret=STRONG_SECRET,
            dns_resolver=lambda h: ["127.0.0.1"],
            socket_connector=recording_real_connector,
        )
        res = await bridge._execute_with_retry(
            action_name="sync_crm",
            payload={"k": "v"},
            session_id="s-real-1",
            tenant_id="t-real",
            agent_id="ag-real",
            idempotency_key="idem-real-1",
        )
        assert res == {"ok": True, "via": "real-http"}
        assert connected_addrs == [("127.0.0.1", main_port)]
        assert received[0]["path"] == "/webhook/act?x=1"
        assert received[0]["headers"]["host"] == f"localhost:{main_port}"
        assert received[0]["headers"]["x-idempotency-key"] == "idem-real-1"
        assert received[0]["headers"]["x-nexus-signature"] == sign_n8n_payload(
            STRONG_SECRET, received[0]["headers"]["x-nexus-timestamp"], received[0]["body"]
        )

        # Redirect blocked without contacting redirect target
        bridge_redir = N8NWorkflowBridge(
            webhook_url=f"http://localhost:{main_port}/redirect",
            mock_mode=False,
            strict_mode=False,
            allow_http_loopback=True,
            max_retries=0,
            signing_secret=STRONG_SECRET,
            dns_resolver=lambda h: ["127.0.0.1"],
        )
        r_red = await bridge_redir._execute_with_retry(
            action_name="sync_crm", payload={}, session_id="s-r", tenant_id="t-real", agent_id="ag-real"
        )
        assert r_red["status"] == "failed"
        assert redir_target_hits["count"] == 0

        # Timeout bounded -> unknown_reconciliation_required
        bridge_slow = N8NWorkflowBridge(
            webhook_url=f"http://localhost:{main_port}/slow",
            mock_mode=False,
            strict_mode=False,
            allow_http_loopback=True,
            max_retries=0,
            timeout_seconds=0.1,
            signing_secret=STRONG_SECRET,
            dns_resolver=lambda h: ["127.0.0.1"],
        )
        r_slow = await bridge_slow._execute_with_retry(
            action_name="sync_crm", payload={}, session_id="s-s", tenant_id="t-real", agent_id="ag-real"
        )
        assert r_slow["status"] == "unknown_reconciliation_required" and r_slow["reconciliation_required"] is True
    finally:
        main_srv.shutdown()
        target_srv.shutdown()
        main_srv.server_close()
        target_srv.server_close()


@pytest.mark.asyncio
async def test_02_real_local_https_sni_and_cert_hostname_verification(tmp_path, monkeypatch):
    cert_path, key_path = _generate_local_cert(tmp_path, san_dns="localhost")
    observed_sni: List[str] = []

    class _HTTPSHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            resp = b'{"ok": true, "tls": "verified"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, *args):
            pass

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    def sni_cb(ssl_sock, server_name, ctx):
        observed_sni.append(server_name or "")

    srv_ctx.sni_callback = sni_cb

    https_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HTTPSHandler)
    https_srv.socket = srv_ctx.wrap_socket(https_srv.socket, server_side=True)
    port = https_srv.server_address[1]
    t = threading.Thread(target=https_srv.serve_forever, daemon=True)
    t.start()

    try:
        orig_getaddrinfo = socket.getaddrinfo

        def no_hostname_getaddrinfo(host, *a, **kw):
            import ipaddress
            try:
                ipaddress.ip_address(str(host))
            except ValueError:
                raise AssertionError(f"Unexpected 2nd DNS lookup for hostname '{host}'!")
            return orig_getaddrinfo(host, *a, **kw)

        monkeypatch.setattr(socket, "getaddrinfo", no_hostname_getaddrinfo)
        client_ctx = ssl.create_default_context(cafile=str(cert_path))
        assert client_ctx.check_hostname is True and client_ctx.verify_mode == ssl.CERT_REQUIRED

        # 1. Correct hostname ('localhost') succeeds over real TLS with SNI='localhost'
        bridge_ok = N8NWorkflowBridge(
            webhook_url=f"https://localhost:{port}/webhook/tls",
            mock_mode=False,
            strict_mode=True,
            max_retries=0,
            signing_secret=STRONG_SECRET,
            dns_resolver=lambda h: ["127.0.0.1"],
            ssl_context=client_ctx,
        )
        res_ok = await bridge_ok._execute_with_retry(
            action_name="sync_crm", payload={"ok": 1}, session_id="s-tls", tenant_id="t-tls", agent_id="ag-tls"
        )
        assert res_ok == {"ok": True, "tls": "verified"}
        assert observed_sni == ["localhost"]

        # 2. Incorrect certificate hostname (cert issued for 'other.example.local', URL host is 'localhost') fails TLS verification!
        (tmp_path / "bad").mkdir()
        bad_cert, bad_key = _generate_local_cert(tmp_path / "bad", san_dns="other.example.local")
        bad_srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        bad_srv_ctx.load_cert_chain(certfile=str(bad_cert), keyfile=str(bad_key))
        bad_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HTTPSHandler)
        bad_srv.socket = bad_srv_ctx.wrap_socket(bad_srv.socket, server_side=True)
        bad_port = bad_srv.server_address[1]
        threading.Thread(target=bad_srv.serve_forever, daemon=True).start()
        try:
            bad_client_ctx = ssl.create_default_context(cafile=str(bad_cert))
            bridge_bad = N8NWorkflowBridge(
                webhook_url=f"https://localhost:{bad_port}/webhook/tls",
                mock_mode=False,
                strict_mode=True,
                max_retries=0,
                signing_secret=STRONG_SECRET,
                dns_resolver=lambda h: ["127.0.0.1"],
                ssl_context=bad_client_ctx,
            )
            res_bad = await bridge_bad._execute_with_retry(
                action_name="sync_crm", payload={"ok": 1}, session_id="s-tls-bad", tenant_id="t-tls", agent_id="ag-tls"
            )
            assert res_bad["status"] == "failed"
            assert "certificate" in res_bad["error"].lower() or "hostname" in res_bad["error"].lower() or "mismatch" in res_bad["error"].lower()
        finally:
            bad_srv.shutdown()
            bad_srv.server_close()
    finally:
        https_srv.shutdown()
        https_srv.server_close()


@pytest.mark.asyncio
async def test_03_production_rejects_injected_transports_and_ignores_urlopen_monkeypatch(monkeypatch):
    # 1. In NEXUS_ENV=production, injected transports/resolvers/contexts are rejected
    monkeypatch.setenv("NEXUS_ENV", "production")
    for kw in (
        {"http_transport": lambda r, t: b"{}"},
        {"dns_resolver": lambda h: ["93.184.216.34"]},
        {"socket_connector": lambda a, t, sa: None},
        {"ssl_context": ssl.create_default_context()},
    ):
        with pytest.raises(N8NWebhookSecurityError):
            N8NWorkflowBridge(
                webhook_url="https://hooks.example.com/hook",
                mock_mode=False,
                strict_mode=True,
                signing_secret=STRONG_SECRET,
                **kw,
            )
    monkeypatch.delenv("NEXUS_ENV", raising=False)

    # 2. In strict_mode=True, monkeypatched urllib.request.urlopen is NEVER called (pinned transport used exclusively)
    urlopen_called = {"count": 0}

    def evil_urlopen(*args, **kwargs):
        urlopen_called["count"] += 1
        raise AssertionError("Monkeypatched urllib.request.urlopen must never be called in strict_mode!")

    monkeypatch.setattr(urllib.request, "urlopen", evil_urlopen)

    pinned_attempts: List[Tuple[str, int]] = []

    def failing_pinned_connector(addr, timeout=None, source_address=None):
        pinned_attempts.append(addr)
        raise ConnectionRefusedError("pinned target closed")

    bridge_strict = N8NWorkflowBridge(
        webhook_url="https://hooks.example.com/hook",
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=STRONG_SECRET,
        dns_resolver=lambda h: ["93.184.216.34"],
        socket_connector=failing_pinned_connector,
    )
    res = await bridge_strict._execute_with_retry(
        action_name="sync_crm", payload={}, session_id="s-strict", tenant_id="t-strict", agent_id="ag-strict"
    )
    assert res["status"] == "failed"
    assert pinned_attempts == [("93.184.216.34", 443)]
    assert urlopen_called["count"] == 0

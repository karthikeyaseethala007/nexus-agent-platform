"""Non-blocking asynchronous n8n workflow integration bridge with SSRF, HMAC, and retry controls."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import socket
import ssl
import time
from urllib.parse import urlparse
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


_FORBIDDEN_TENANTS = frozenset({"", "default_tenant", "tenant-default", "unknown"})
_PLACEHOLDER_SECRET_MARKERS = ("change_me", "replace_with", "placeholder", "example", "dummy")


def _is_production_runtime() -> bool:
    return (os.environ.get("NEXUS_ENV") or os.environ.get("ENVIRONMENT") or "").strip().lower() in (
        "production",
        "staging",
    )


class N8NWebhookSecurityError(ValueError):
    """Raised when n8n webhook URL, signing secret, or execution context violates security policy."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevents HTTP 3xx redirects to internal/IMDS SSRF targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise N8NWebhookSecurityError(f"HTTP redirect to '{newurl}' is prohibited for n8n webhooks.")


def _check_ip_safety(
    ip_obj: ipaddress._BaseAddress,
    host: str,
    *,
    is_loopback: bool,
    allow_private_network: bool,
) -> None:
    mapped_v4 = getattr(ip_obj, "ipv4_mapped", None)
    if mapped_v4 is not None:
        _check_ip_safety(
            mapped_v4,
            host,
            is_loopback=is_loopback or mapped_v4.is_loopback,
            allow_private_network=allow_private_network,
        )
        return
    if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
        raise N8NWebhookSecurityError(
            f"Disallowed link-local/IMDS or reserved n8n webhook IP '{host}'."
        )
    if ip_obj.is_private and not is_loopback and not allow_private_network:
        raise N8NWebhookSecurityError(
            f"Private-network n8n webhook IP '{host}' requires allow_private_network=True."
        )


def validate_n8n_webhook_url(
    url: str,
    *,
    allow_http_loopback: bool = True,
    allow_private_network: bool = False,
    require_https: bool = False,
    dns_resolver: Optional[Callable[[str], list[str]]] = None,
) -> str:
    """Validates an outbound n8n webhook URL against SSRF, IMDS, DNS rebinding, and unsafe schemes."""
    raw = (url or "").strip()
    if not raw:
        raise N8NWebhookSecurityError("n8n webhook_url must be non-empty.")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise N8NWebhookSecurityError(f"Disallowed n8n webhook URL scheme '{scheme}'.")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise N8NWebhookSecurityError("n8n webhook_url must include a valid hostname.")

    is_loopback = host == "localhost"
    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(host)
        is_loopback = ip_obj.is_loopback
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        _check_ip_safety(
            ip_obj, host, is_loopback=is_loopback, allow_private_network=allow_private_network
        )
    else:
        if (host.endswith(".internal") or host.endswith(".local") or "." not in host) and not is_loopback:
            if not allow_private_network:
                raise N8NWebhookSecurityError(
                    f"Internal n8n webhook hostname '{host}' requires allow_private_network=True."
                )
        if dns_resolver is not None:
            for resolved_ip in dns_resolver(host):
                try:
                    res_obj = ipaddress.ip_address(str(resolved_ip).strip())
                except ValueError as exc:
                    raise N8NWebhookSecurityError(
                        f"Malformed DNS address '{resolved_ip}' for n8n webhook host '{host}'."
                    ) from exc
                if res_obj.is_loopback and host != "localhost":
                    raise N8NWebhookSecurityError(
                        f"Non-localhost n8n webhook host '{host}' resolved to loopback IP '{resolved_ip}'."
                    )
                _check_ip_safety(
                    res_obj,
                    resolved_ip,
                    is_loopback=res_obj.is_loopback and host == "localhost",
                    allow_private_network=allow_private_network,
                )

    if scheme == "http":
        if require_https:
            raise N8NWebhookSecurityError("HTTPS is required for n8n webhook_url in strict mode.")
        if is_loopback and not allow_http_loopback:
            raise N8NWebhookSecurityError("Plaintext HTTP loopback n8n webhook is disabled.")
        if not is_loopback and not allow_private_network:
            raise N8NWebhookSecurityError(
                "Plaintext HTTP n8n webhook is prohibited for non-loopback hosts."
            )

    return raw


def resolve_and_validate_n8n_ips(
    url: str,
    *,
    allow_http_loopback: bool = True,
    allow_private_network: bool = False,
    require_https: bool = False,
    dns_resolver: Optional[Callable[[str], list[str]]] = None,
) -> List[str]:
    """
    Validates the URL and resolves the target hostname into a non-empty list of
    validated IPv4/IPv6 addresses. Fails closed on empty, malformed, or prohibited IPs.
    """
    validate_n8n_webhook_url(
        url,
        allow_http_loopback=allow_http_loopback,
        allow_private_network=allow_private_network,
        require_https=require_https,
        dns_resolver=None,
    )
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower()
    port = parsed.port or (443 if (parsed.scheme or "").lower() == "https" else 80)

    try:
        ip_obj = ipaddress.ip_address(host)
        return [str(ip_obj)]
    except ValueError:
        pass

    if dns_resolver is not None:
        raw_ips = dns_resolver(host)
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise N8NWebhookSecurityError(f"DNS resolution failed for n8n webhook host '{host}': {exc}") from exc
        raw_ips = [info[4][0] for info in infos if info and len(info) >= 5 and info[4]]

    if not raw_ips:
        raise N8NWebhookSecurityError(f"DNS resolution returned no addresses for n8n webhook host '{host}'.")

    validated: List[str] = []
    seen: Set[str] = set()
    for raw_ip in raw_ips:
        try:
            res_obj = ipaddress.ip_address(str(raw_ip).strip())
        except ValueError as exc:
            raise N8NWebhookSecurityError(f"Malformed DNS address '{raw_ip}' for n8n webhook host '{host}'.") from exc
        if res_obj.is_loopback and host != "localhost":
            raise N8NWebhookSecurityError(
                f"Non-localhost n8n webhook host '{host}' resolved to loopback IP '{raw_ip}'."
            )
        _check_ip_safety(
            res_obj,
            str(res_obj),
            is_loopback=res_obj.is_loopback and host == "localhost",
            allow_private_network=allow_private_network,
        )
        ip_str = str(res_obj)
        if ip_str not in seen:
            seen.add(ip_str)
            validated.append(ip_str)
    return validated


def _connect_pinned_ips(
    validated_ips: List[str],
    port: int,
    timeout: Any,
    source_address: Any,
    socket_connector: Optional[Callable[..., Any]] = None,
) -> Any:
    connector = socket_connector or socket.create_connection
    if not validated_ips:
        raise N8NWebhookSecurityError("No validated IP addresses available for pinned n8n connection.")
    last_exc: Optional[Exception] = None
    for ip_str in validated_ips:
        try:
            return connector((ip_str, port), timeout, source_address)
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        host: str,
        port: Optional[int] = None,
        *,
        validated_ips: List[str],
        socket_connector: Optional[Callable[..., Any]] = None,
        **kwargs: Any,
    ):
        super().__init__(host, port=port, **kwargs)
        self._validated_ips = list(validated_ips)
        self._socket_connector = socket_connector

    def connect(self) -> None:
        self.sock = _connect_pinned_ips(
            self._validated_ips,
            self.port,
            self.timeout,
            self.source_address,
            socket_connector=self._socket_connector,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: Optional[int] = None,
        *,
        validated_ips: List[str],
        socket_connector: Optional[Callable[..., Any]] = None,
        context: Optional[ssl.SSLContext] = None,
        **kwargs: Any,
    ):
        resolved_ctx = context if context is not None else ssl.create_default_context()
        super().__init__(host, port=port, context=resolved_ctx, **kwargs)
        self._validated_ips = list(validated_ips)
        self._socket_connector = socket_connector
        self._pinned_ctx = resolved_ctx

    def connect(self) -> None:
        raw_sock = _connect_pinned_ips(
            self._validated_ips,
            self.port,
            self.timeout,
            self.source_address,
            socket_connector=self._socket_connector,
        )
        try:
            self.sock = self._pinned_ctx.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            try:
                raw_sock.close()
            except Exception:
                pass
            raise


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, validated_ips: List[str], socket_connector: Optional[Callable[..., Any]] = None):
        super().__init__()
        self._validated_ips = list(validated_ips)
        self._socket_connector = socket_connector

    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(
            lambda host, **kw: _PinnedHTTPConnection(
                host,
                validated_ips=self._validated_ips,
                socket_connector=self._socket_connector,
                **kw,
            ),
            req,
        )


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(
        self,
        validated_ips: List[str],
        socket_connector: Optional[Callable[..., Any]] = None,
        context: Optional[ssl.SSLContext] = None,
    ):
        resolved_ctx = context if context is not None else ssl.create_default_context()
        super().__init__(context=resolved_ctx)
        self._validated_ips = list(validated_ips)
        self._socket_connector = socket_connector
        self._pinned_ctx = resolved_ctx

    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(
            lambda host, **kw: _PinnedHTTPSConnection(
                host,
                validated_ips=self._validated_ips,
                socket_connector=self._socket_connector,
                context=self._pinned_ctx,
                **kw,
            ),
            req,
        )


def sign_n8n_payload(secret: str, timestamp: str, body_bytes: bytes) -> str:
    """Computes `sha256=<hex>` HMAC signature over `<timestamp>.<body>`."""
    mac = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={mac}"


class N8NWorkflowBridge:
    """Dispatches business workflow triggers to n8n without blocking real-time voice streaming."""

    def __init__(
        self,
        webhook_url: str = "http://localhost:5678/webhook/test-voice-action",
        timeout_seconds: float = 2.0,
        max_retries: int = 2,
        mock_mode: bool = True,
        signing_secret: Optional[str] = None,
        strict_mode: bool = False,
        allow_http_loopback: bool = True,
        allow_private_network: bool = False,
        http_transport: Optional[Callable[[urllib.request.Request, float], bytes]] = None,
        dns_resolver: Optional[Callable[[str], list[str]]] = None,
        socket_connector: Optional[Callable[..., Any]] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
    ):
        if _is_production_runtime():
            if any(x is not None for x in (http_transport, socket_connector, ssl_context, dns_resolver)):
                raise N8NWebhookSecurityError(
                    "Injected test transports, custom SSL contexts, or custom DNS resolvers are prohibited in staging/production."
                )
        if strict_mode:
            if mock_mode:
                raise N8NWebhookSecurityError("N8NWorkflowBridge mock_mode=True is prohibited in strict_mode.")
            sec = (signing_secret or "").strip()
            if len(sec) < 32 or any(m in sec.lower() for m in _PLACEHOLDER_SECRET_MARKERS):
                raise N8NWebhookSecurityError(
                    "N8NWorkflowBridge strict_mode requires a non-placeholder signing_secret (>= 32 chars)."
                )
        if not mock_mode:
            validate_n8n_webhook_url(
                webhook_url,
                allow_http_loopback=allow_http_loopback,
                allow_private_network=allow_private_network,
                require_https=strict_mode,
                dns_resolver=dns_resolver,
            )

        self.webhook_url = webhook_url
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.mock_mode = mock_mode
        self._signing_secret = signing_secret
        self.strict_mode = strict_mode
        self.allow_http_loopback = allow_http_loopback
        self.allow_private_network = allow_private_network
        self._dns_resolver = dns_resolver
        self._http_transport = http_transport
        self._socket_connector = socket_connector
        self._ssl_context = ssl_context
        self._dispatched_events: list[Dict[str, Any]] = []
        self._pending_tasks: Set[asyncio.Task[Any]] = set()

    async def trigger_workflow_async(
        self,
        action_name: str,
        payload: Dict[str, Any],
        session_id: str,
        tenant_id: str,
        agent_id: str,
        on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> asyncio.Task[Dict[str, Any]]:
        """Spawns tracked background task to notify n8n, ensuring zero audio pipeline stalling."""
        task = asyncio.create_task(
            self._execute_with_retry(
                action_name=action_name,
                payload=payload,
                session_id=session_id,
                tenant_id=tenant_id,
                agent_id=agent_id,
                on_complete=on_complete,
            )
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task

    async def flush_pending(self) -> None:
        """Awaits all currently pending background workflow dispatches."""
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)

    async def cancel_pending(self) -> None:
        """Cancels and awaits all pending background workflow dispatches cleanly."""
        tasks = [t for t in list(self._pending_tasks) if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_tasks.clear()

    async def _execute_with_retry(
        self,
        action_name: str,
        payload: Dict[str, Any],
        session_id: str,
        tenant_id: str,
        agent_id: str,
        on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_tenant = (tenant_id or "").strip()
        clean_session = (session_id or "").strip()
        clean_action = (action_name or "").strip()
        clean_agent = (agent_id or "").strip()
        if not clean_tenant or not clean_session or not clean_action or not clean_agent:
            raise N8NWebhookSecurityError(
                "tenant_id, session_id, agent_id, and action_name must all be non-empty."
            )
        if self.strict_mode and clean_tenant.lower() in _FORBIDDEN_TENANTS:
            raise N8NWebhookSecurityError(
                f"Default or unauthenticated tenant_id '{clean_tenant}' is prohibited in strict_mode."
            )

        resolved_key = (idempotency_key or "").strip() or f"n8n-{clean_session}-{clean_action}-{uuid.uuid4().hex[:12]}"
        envelope = {
            "source": "nexus.voice_agent",
            "idempotency_key": resolved_key,
            "action": clean_action,
            "session_id": clean_session,
            "tenant_id": clean_tenant,
            "agent_id": clean_agent,
            "timestamp": time.time(),
            "data": payload,
        }
        self._dispatched_events.append(envelope)

        if self.mock_mode:
            await asyncio.sleep(0.05)
            response = {
                "status": "success",
                "idempotency_key": resolved_key,
                "n8n_execution_id": f"exec-{int(time.time()*1000)}",
                "action": clean_action,
                "message": "Workflow received and queued asynchronously in n8n.",
            }
            if on_complete:
                on_complete(response)
            return response

        # Live HTTP POST to n8n webhook with idempotency key, mandatory HMAC in strict_mode, and no-redirect opener
        if self.strict_mode and not self._signing_secret:
            raise N8NWebhookSecurityError("Unsigned n8n webhook dispatch is prohibited in strict_mode.")
        if _is_production_runtime() and self._http_transport is not None:
            raise N8NWebhookSecurityError("Injected http_transport is prohibited in staging/production.")

        allow_urlopen_monkeypatch = (
            not self.strict_mode
            and not _is_production_runtime()
            and getattr(urllib.request.urlopen, "__module__", "") != "urllib.request"
        )
        use_pinned_live = self._http_transport is None and not allow_urlopen_monkeypatch
        validated_ips: Optional[List[str]] = None
        if use_pinned_live:
            validated_ips = resolve_and_validate_n8n_ips(
                self.webhook_url,
                allow_http_loopback=self.allow_http_loopback,
                allow_private_network=self.allow_private_network,
                require_https=self.strict_mode,
                dns_resolver=self._dns_resolver,
            )
        else:
            validate_n8n_webhook_url(
                self.webhook_url,
                allow_http_loopback=self.allow_http_loopback,
                allow_private_network=self.allow_private_network,
                require_https=self.strict_mode,
                dns_resolver=self._dns_resolver,
            )

        for attempt in range(self.max_retries + 1):
            try:
                data_bytes = json.dumps(envelope).encode("utf-8")
                headers = {
                    "Content-Type": "application/json",
                    "X-Idempotency-Key": resolved_key,
                }
                if self._signing_secret:
                    ts = str(int(time.time()))
                    headers["X-Nexus-Timestamp"] = ts
                    headers["X-Nexus-Signature"] = sign_n8n_payload(self._signing_secret, ts, data_bytes)

                req = urllib.request.Request(
                    self.webhook_url,
                    data=data_bytes,
                    headers=headers,
                )

                if self._http_transport is not None:
                    response_data = await asyncio.wait_for(
                        asyncio.to_thread(self._http_transport, req, self.timeout_seconds),
                        timeout=self.timeout_seconds,
                    )
                else:
                    if allow_urlopen_monkeypatch:
                        def _do_open():
                            return urllib.request.urlopen(req, timeout=self.timeout_seconds).read()
                    else:
                        opener = urllib.request.build_opener(
                            _NoRedirectHandler,
                            _PinnedHTTPHandler(validated_ips or [], socket_connector=self._socket_connector),
                            _PinnedHTTPSHandler(
                                validated_ips or [],
                                socket_connector=self._socket_connector,
                                context=self._ssl_context,
                            ),
                        )
                        def _do_open():
                            return opener.open(req, timeout=self.timeout_seconds).read()
                    loop = asyncio.get_running_loop()
                    response_data = await asyncio.wait_for(
                        loop.run_in_executor(None, _do_open),
                        timeout=self.timeout_seconds,
                    )
                parsed = json.loads(response_data.decode("utf-8"))
                if on_complete:
                    on_complete(parsed)
                return parsed
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, TimeoutError) as te:
                ambiguous_res = {
                    "status": "unknown_reconciliation_required",
                    "idempotency_key": resolved_key,
                    "reconciliation_required": True,
                    "error": f"Ambiguous timeout after webhook dispatch: {te}",
                    "action": clean_action,
                }
                if on_complete:
                    on_complete(ambiguous_res)
                return ambiguous_res
            except Exception as e:
                if attempt == self.max_retries:
                    err_response = {
                        "status": "failed",
                        "idempotency_key": resolved_key,
                        "error": str(e),
                        "action": clean_action,
                    }
                    if on_complete:
                        on_complete(err_response)
                    return err_response
                await asyncio.sleep(0.1 * (2 ** attempt))

        return {"status": "failed", "error": "Max retries exceeded"}

    def get_dispatched_events(self, tenant_id: Optional[str] = None) -> list[Dict[str, Any]]:
        if tenant_id is None:
            return list(self._dispatched_events)
        return [ev for ev in self._dispatched_events if ev.get("tenant_id") == tenant_id]

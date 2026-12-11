"""
Trusted Carrier WebSocket Edge & Distributed 7-State Takeover Coordinator (Phase 3B.2.9).

Hardened local Carrier Edge enforcement:
1. Atomic Carrier Egress & Revocation (`CarrierEgressGate`):
   - Eliminates untracked `loop.create_task()` sends on the carrier socket path.
   - Enforces explicit revocation ordering:
     `ACTIVE -> REVOKING -> SENDS_DRAINED -> SOCKET_CLOSED -> REVOKED`
   - Tracks every admitted send task atomically against revocation and drains admitted
     sends (surfacing errors/timeouts) before closing the carrier WebSocket.
2. Carrier-Native WebSocket Authentication (`CarrierAuthState`):
   - Explicit state machine:
     `CONNECTED_UNAUTHENTICATED -> START_RECEIVED -> AUTHENTICATED -> MEDIA_ADMITTED` (or `REJECTED`)
   - Twilio: Validates `X-Twilio-Signature` on the WebSocket handshake using trusted-proxy
     URL reconstruction and validates one-time session capability in `start.customParameters`.
   - Exotel: Accepts WS only into `CONNECTED_UNAUTHENTICATED` with strict `pre_auth_timeout_sec`,
     requires `connected -> start`, validates one-time capability in `start.custom_parameters`
     (no undocumented headers or query-string tokens), and rejects media before auth.
3. Authenticated Internal Media Channel (`/edge/v1/internal/stream`) & 7-State Orchestrator.
"""

from __future__ import annotations

import asyncio
import base64
import collections
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import inspect
import json
import logging
import secrets
import threading
import time
from typing import Any, Callable, Coroutine, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse
import uuid

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, status
import httpx

from src.core.egress_gate import EgressSendResult
from src.core.observability import scrub_sensitive_string
from src.telephony.exotel_stream_handler import ExotelVoiceStreamHandler
from src.telephony.sfu_fencing import LiveKitEvictionError, TakeoverState
from src.telephony.twilio_stream_handler import TwilioMediaStreamHandler
from src.telephony.twilio_validator import TwilioRequestValidator
from src.web.security_middleware import TrustedProxyConfig

logger = logging.getLogger("nexus.telephony.carrier_edge")

ALLOWED_EDGE_MEDIA_TYPES = frozenset({"audio", "dtmf", "mark", "clear", "stop", "ping", "consent_gate"})
MAX_EDGE_FRAME_BYTES = 65536
_FORBIDDEN_QUERY_SECRET_KEYS = frozenset(
    {"token", "auth", "edge_token", "access_token", "authorization", "capability", "cap", "nexus_cap"}
)


class EdgeAuthorizationError(PermissionError):
    """Raised when edge token verification, nonce consumption, or session validation fails."""


class CarrierEdgeRevocationError(RuntimeError):
    """Raised when carrier edge socket closure cannot be independently confirmed."""


class EdgeEgressState(str, Enum):
    ACTIVE = "ACTIVE"
    REVOKING = "REVOKING"
    SENDS_DRAINED = "SENDS_DRAINED"
    SOCKET_CLOSED = "SOCKET_CLOSED"
    REVOKED = "REVOKED"


class CarrierAuthState(str, Enum):
    CONNECTED_UNAUTHENTICATED = "CONNECTED_UNAUTHENTICATED"
    START_RECEIVED = "START_RECEIVED"
    AUTHENTICATED = "AUTHENTICATED"
    MEDIA_ADMITTED = "MEDIA_ADMITTED"
    REJECTED = "REJECTED"


@dataclass(frozen=True)
class EdgeRevocationReport:
    closed_confirmed: bool
    clean_drain: bool
    drain_timed_out: bool
    drain_errors: Tuple[str, ...]
    in_flight_at_fence: int
    states_observed: Tuple[str, ...]
    drain_duration_ms: float
    total_latency_ms: float
    socket_closed_at: Optional[float] = None


class CarrierEgressGate:
    """
    Synchronized, tracked asynchronous egress gate for an active carrier WebSocket.

    Guarantees atomic admission/registration relative to `REVOKING`, awaits all admitted
    in-flight sends (never silently dropping task exceptions), closes the underlying socket
    only after the drain decision, and serializes duplicate revocations cleanly.
    """

    def __init__(
        self,
        *,
        carrier: str,
        raw_sender: Callable[[str], Coroutine[Any, Any, None]],
        send_timeout_sec: Optional[float] = 2.0,
        drain_timeout_sec: float = 1.5,
    ) -> None:
        self.carrier = carrier
        self._raw_sender = raw_sender
        self.send_timeout_sec = send_timeout_sec
        self.drain_timeout_sec = float(drain_timeout_sec)

        self._sync_lock = threading.RLock()
        self._admission_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()

        self._state: EdgeEgressState = EdgeEgressState.ACTIVE
        self._state_history: List[str] = [EdgeEgressState.ACTIVE.value]
        self._in_flight: Dict[str, asyncio.Task[EgressSendResult]] = {}
        self._in_flight_meta: Dict[str, Dict[str, Any]] = {}
        self._drain_errors: List[str] = []
        self._drain_timed_out: bool = False
        self._clean_drain: bool = True
        self._cached_report: Optional[EdgeRevocationReport] = None

        self.admitted_count: int = 0
        self.rejected_count: int = 0
        self.completed_count: int = 0
        self.failed_count: int = 0
        self.revoked_reason: Optional[str] = None

    @property
    def state(self) -> EdgeEgressState:
        with self._sync_lock:
            return self._state

    @property
    def is_active(self) -> bool:
        with self._sync_lock:
            return self._state == EdgeEgressState.ACTIVE

    @property
    def in_flight_count(self) -> int:
        with self._sync_lock:
            return len(self._in_flight)

    @property
    def state_history(self) -> Tuple[str, ...]:
        with self._sync_lock:
            return tuple(self._state_history)

    def _reject_result(self, reason: str, *, admitted: bool = False) -> EgressSendResult:
        with self._sync_lock:
            self.rejected_count += 1
        return EgressSendResult(
            admitted=admitted,
            dispatched=False,
            completed=False,
            rejected_before_dispatch=True,
            completed_after_fence=False,
            reason=reason,
        )

    async def send_text(self, payload: str, *, operation: str = "media") -> EgressSendResult:
        """Atomically admits, registers, executes, and awaits an outbound carrier socket send."""
        with self._sync_lock:
            if self._state != EdgeEgressState.ACTIVE:
                return self._reject_result(f"EDGE_GATE_{self._state.value}")

        async with self._admission_lock:
            with self._sync_lock:
                if self._state != EdgeEgressState.ACTIVE:
                    return self._reject_result(f"EDGE_GATE_{self._state.value}")
                op_id = uuid.uuid4().hex
                self.admitted_count += 1
                self._in_flight_meta[op_id] = {"operation": operation}
                task = asyncio.create_task(
                    self._run_admitted_send(op_id, payload),
                    name=f"carrier-edge-send-{self.carrier}-{op_id[:8]}",
                )
                self._in_flight[op_id] = task

        try:
            return await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            raise

    def schedule_tracked_send(
        self,
        payload: str,
        *,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        operation: str = "callback",
    ) -> Optional[asyncio.Task[EgressSendResult]]:
        """
        Atomically checks ACTIVE state and registers a scheduled send task under `_sync_lock`.
        Returns None (and rejects without creating a task) if revocation has begun.
        """
        eff_loop = loop or asyncio.get_running_loop()
        with self._sync_lock:
            if self._state != EdgeEgressState.ACTIVE:
                self.rejected_count += 1
                return None
            op_id = uuid.uuid4().hex
            self.admitted_count += 1
            self._in_flight_meta[op_id] = {"operation": operation}
            task = eff_loop.create_task(
                self._run_admitted_send(op_id, payload),
                name=f"carrier-edge-sched-{self.carrier}-{op_id[:8]}",
            )
            self._in_flight[op_id] = task
            return task

    async def _run_admitted_send(self, op_id: str, payload: str) -> EgressSendResult:
        try:
            with self._sync_lock:
                # Note: if REVOKING has started only for *after-fence* check vs already admitted,
                # sends admitted before REVOKING proceed to drain cleanly UNLESS state already passed SENDS_DRAINED.
                if self._state in (EdgeEgressState.SENDS_DRAINED, EdgeEgressState.SOCKET_CLOSED, EdgeEgressState.REVOKED):
                    return self._reject_result(f"EDGE_GATE_{self._state.value}", admitted=True)
            coro = self._raw_sender(payload)
            if self.send_timeout_sec is not None:
                await asyncio.wait_for(coro, timeout=self.send_timeout_sec)
            else:
                await coro
            with self._sync_lock:
                self.completed_count += 1
                after_fence = self._state != EdgeEgressState.ACTIVE
            return EgressSendResult(
                admitted=True,
                dispatched=True,
                completed=True,
                rejected_before_dispatch=False,
                completed_after_fence=after_fence,
            )
        except (asyncio.TimeoutError, TimeoutError):
            with self._sync_lock:
                self.failed_count += 1
                self._drain_errors.append(f"{op_id[:8]}:TimeoutError")
            return EgressSendResult(
                admitted=True,
                dispatched=True,
                completed=False,
                rejected_before_dispatch=False,
                completed_after_fence=self._state != EdgeEgressState.ACTIVE,
                timed_out=True,
                failed=True,
                reason="CARRIER_SEND_TIMEOUT",
            )
        except asyncio.CancelledError:
            with self._sync_lock:
                meta = self._in_flight_meta.get(op_id) or {}
                gate_cancelled = bool(meta.get("gate_cancelled", False))
                self.failed_count += 1
                self._drain_errors.append(f"{op_id[:8]}:CancelledError")
            if not gate_cancelled:
                raise
            return EgressSendResult(
                admitted=True,
                dispatched=False,
                completed=False,
                rejected_before_dispatch=False,
                completed_after_fence=self._state != EdgeEgressState.ACTIVE,
                cancelled=True,
                failed=True,
                reason="CARRIER_SEND_CANCELLED",
            )
        except Exception as exc:
            with self._sync_lock:
                self.failed_count += 1
                self._drain_errors.append(f"{op_id[:8]}:{type(exc).__name__}")
            return EgressSendResult(
                admitted=True,
                dispatched=True,
                completed=False,
                rejected_before_dispatch=False,
                completed_after_fence=self._state != EdgeEgressState.ACTIVE,
                failed=True,
                reason=f"CARRIER_SEND_ERROR:{type(exc).__name__}",
            )
        finally:
            with self._sync_lock:
                self._in_flight.pop(op_id, None)
                self._in_flight_meta.pop(op_id, None)

    async def revoke_and_drain(
        self,
        *,
        close_fn: Callable[[], Coroutine[Any, Any, Any]],
        reason: str = "GENERATION_SUPERSEDED",
        drain_timeout_sec: Optional[float] = None,
        close_timeout_sec: float = 1.5,
    ) -> EdgeRevocationReport:
        """
        Executes strict revocation lifecycle:
          ACTIVE -> REVOKING -> SENDS_DRAINED -> SOCKET_CLOSED -> REVOKED
        Idempotent across concurrent and repeated calls without deadlocks.
        """
        t_total0 = time.perf_counter()
        eff_drain_timeout = float(drain_timeout_sec if drain_timeout_sec is not None else self.drain_timeout_sec)

        with self._sync_lock:
            if self._state == EdgeEgressState.ACTIVE:
                self._state = EdgeEgressState.REVOKING
                self._state_history.append(EdgeEgressState.REVOKING.value)
                self.revoked_reason = reason

        async with self._close_lock:
            with self._sync_lock:
                if self._state == EdgeEgressState.REVOKED and self._cached_report is not None:
                    return self._cached_report
                tasks = list(self._in_flight.values())
                in_flight_snapshot = len(tasks)

            t_drain0 = time.perf_counter()
            if tasks:
                done, pending = await asyncio.wait(tasks, timeout=eff_drain_timeout)
                if pending:
                    pending_set = set(pending)
                    with self._sync_lock:
                        self._drain_timed_out = True
                        self._clean_drain = False
                        self._drain_errors.append(f"DRAIN_TIMEOUT:{len(pending)}")
                        for pending_op_id, pending_task in self._in_flight.items():
                            if pending_task in pending_set and pending_op_id in self._in_flight_meta:
                                self._in_flight_meta[pending_op_id]["gate_cancelled"] = True
                    for p in pending:
                        p.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)

                for t in done:
                    if t.cancelled():
                        with self._sync_lock:
                            self._clean_drain = False
                    else:
                        try:
                            res = t.result()
                            if isinstance(res, EgressSendResult) and (res.failed or res.timed_out or res.cancelled):
                                with self._sync_lock:
                                    self._clean_drain = False
                        except Exception as exc:
                            with self._sync_lock:
                                self._clean_drain = False
                                self._drain_errors.append(type(exc).__name__)

            with self._sync_lock:
                if self._drain_errors:
                    self._clean_drain = False
                drain_ms = round((time.perf_counter() - t_drain0) * 1000.0, 3)
                self._state = EdgeEgressState.SENDS_DRAINED
                self._state_history.append(EdgeEgressState.SENDS_DRAINED.value)

            # Only close socket AFTER drain finishes!
            closed_ok = True
            closed_at: Optional[float] = None
            try:
                await asyncio.wait_for(close_fn(), timeout=close_timeout_sec)
                closed_at = time.time()
            except asyncio.TimeoutError:
                closed_ok = False
                with self._sync_lock:
                    self._drain_errors.append("CARRIER_SOCKET_CLOSE_TIMEOUT")
            except Exception as exc:
                closed_ok = False
                with self._sync_lock:
                    self._drain_errors.append(f"SOCKET_CLOSE_{type(exc).__name__}")

            with self._sync_lock:
                if closed_ok:
                    self._state = EdgeEgressState.SOCKET_CLOSED
                    self._state_history.append(EdgeEgressState.SOCKET_CLOSED.value)
                self._state = EdgeEgressState.REVOKED
                self._state_history.append(EdgeEgressState.REVOKED.value)
                report = EdgeRevocationReport(
                    closed_confirmed=closed_ok,
                    clean_drain=self._clean_drain and not self._drain_timed_out,
                    drain_timed_out=self._drain_timed_out,
                    drain_errors=tuple(self._drain_errors),
                    in_flight_at_fence=in_flight_snapshot,
                    states_observed=tuple(self._state_history),
                    drain_duration_ms=drain_ms,
                    total_latency_ms=round((time.perf_counter() - t_total0) * 1000.0, 3),
                    socket_closed_at=closed_at,
                )
                self._cached_report = report
                return report


# ---------------------------------------------------------------------------
# Authorization Tokens & Carrier Capabilities (HMAC-SHA256, One-Time Bound)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EdgeAuthorizationPayload:
    tenant_id: str
    carrier: str
    call_sid: str
    fencing_generation: int
    edge_session_id: str
    worker_id: str
    nonce: str
    iat: int
    exp: int
    aud: str = "nexus-carrier-edge"


@dataclass(frozen=True)
class CarrierCapabilityPayload:
    tenant_id: str
    nonce: str
    exp: int
    binding_hash: str
    require_account_sid: bool = False
    require_stream_sid: bool = False
    require_session_id: bool = False
    carrier: str = ""
    call_sid: str = ""
    account_sid: str = ""
    fencing_generation: int = 0
    edge_session_id: str = ""
    worker_id: str = ""
    expected_stream_sid: Optional[str] = None
    session_id: str = ""


def compute_carrier_binding_hash(
    *,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    account_sid: str,
    fencing_generation: int,
    edge_session_id: str,
    worker_id: str,
    expected_stream_sid: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """Computes a fixed-length opaque SHA-256 binding digest over session identity fields."""
    fields = [
        (tenant_id or "").strip(),
        (carrier or "").strip().lower(),
        (call_sid or "").strip(),
        (account_sid or "").strip(),
        str(int(fencing_generation)),
        (edge_session_id or "").strip(),
        (worker_id or "").strip(),
        (expected_stream_sid or "").strip(),
    ]
    clean_sess = (session_id or "").strip()
    if clean_sess:
        fields.append(clean_sess)
    canonical = "|".join(fields).encode("utf-8")
    digest = hashlib.sha256(canonical).digest()[:24]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def mint_edge_authorization_token(
    *,
    secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    fencing_generation: int,
    edge_session_id: str,
    worker_id: str,
    ttl_sec: float = 30.0,
    nonce: Optional[str] = None,
) -> Tuple[str, EdgeAuthorizationPayload]:
    """Mints a short-lived, one-time, generation-bound HMAC-SHA256 edge authorization token."""
    clean_secret = (secret or "").strip()
    if len(clean_secret) < 16:
        raise ValueError("edge auth secret must be at least 16 characters.")
    if ttl_sec <= 0 or ttl_sec > 120:
        raise ValueError("edge auth ttl_sec must be within (0, 120].")
    clean_tenant = (tenant_id or "").strip()
    clean_carrier = (carrier or "").strip().lower()
    clean_sid = (call_sid or "").strip()
    clean_edge_sid = (edge_session_id or "").strip()
    clean_worker = (worker_id or "").strip()
    if not (clean_tenant and clean_carrier and clean_sid and clean_edge_sid and clean_worker):
        raise ValueError("All binding fields are required for edge authorization token.")

    now = int(time.time())
    exp = now + max(1, int(ttl_sec))
    tok_nonce = nonce or secrets.token_hex(16)
    payload_obj = {
        "aud": "nexus-carrier-edge",
        "tenant_id": clean_tenant,
        "carrier": clean_carrier,
        "call_sid": clean_sid,
        "fencing_generation": int(fencing_generation),
        "edge_session_id": clean_edge_sid,
        "worker_id": clean_worker,
        "nonce": tok_nonce,
        "iat": now,
        "exp": exp,
    }
    raw_json = json.dumps(payload_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body_b64 = base64.urlsafe_b64encode(raw_json).decode("ascii").rstrip("=")
    sig = hmac.new(clean_secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).hexdigest()
    token = f"{body_b64}.{sig}"
    parsed = EdgeAuthorizationPayload(
        tenant_id=clean_tenant,
        carrier=clean_carrier,
        call_sid=clean_sid,
        fencing_generation=int(fencing_generation),
        edge_session_id=clean_edge_sid,
        worker_id=clean_worker,
        nonce=tok_nonce,
        iat=now,
        exp=exp,
    )
    return token, parsed


def verify_edge_authorization_token(
    *,
    secret: str,
    token: str,
    now_ts: Optional[float] = None,
) -> Optional[EdgeAuthorizationPayload]:
    """Verifies HMAC-SHA256 signature, audience, and expiry without returning secrets."""
    if not secret or not token or "." not in token:
        return None
    try:
        body_b64, sig = token.split(".", 1)
        expected = hmac.new(secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        pad = "=" * ((4 - len(body_b64) % 4) % 4)
        obj = json.loads(base64.urlsafe_b64decode(body_b64 + pad).decode("utf-8"))
        if obj.get("aud") != "nexus-carrier-edge":
            return None
        now = float(now_ts if now_ts is not None else time.time())
        if int(obj["exp"]) <= now:
            return None
        return EdgeAuthorizationPayload(
            tenant_id=str(obj["tenant_id"]),
            carrier=str(obj["carrier"]),
            call_sid=str(obj["call_sid"]),
            fencing_generation=int(obj["fencing_generation"]),
            edge_session_id=str(obj["edge_session_id"]),
            worker_id=str(obj["worker_id"]),
            nonce=str(obj["nonce"]),
            iat=int(obj["iat"]),
            exp=int(obj["exp"]),
        )
    except Exception:
        return None


def mint_carrier_capability_token(
    *,
    secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    account_sid: str,
    fencing_generation: int,
    edge_session_id: str,
    worker_id: str,
    expected_stream_sid: Optional[str] = None,
    session_id: Optional[str] = None,
    ttl_sec: float = 30.0,
    nonce: Optional[str] = None,
) -> Tuple[str, CarrierCapabilityPayload]:
    """
    Mints a compact (<256 chars), PII-free, short-lived, one-time capability cryptographically
    bound to session identity via HMAC-SHA256(ncap1.<payload>), suitable for carrier
    `start.customParameters` / `start.custom_parameters` delivery (including Exotel's 256-char limit).
    Never included in WebSocket query strings.
    """
    clean_secret = (secret or "").strip()
    if len(clean_secret) < 16:
        raise ValueError("edge auth secret must be at least 16 characters.")
    if ttl_sec <= 0 or ttl_sec > 120:
        raise ValueError("carrier capability ttl_sec must be within (0, 120].")
    clean_t = (tenant_id or "").strip()
    clean_c = (carrier or "").strip().lower()
    clean_s = (call_sid or "").strip()
    clean_a = (account_sid or "").strip()
    clean_e = (edge_session_id or "").strip()
    clean_w = (worker_id or "").strip()
    clean_m = (expected_stream_sid or "").strip()
    clean_sess = (session_id or "").strip()
    if not (clean_t and clean_c and clean_s and clean_e and clean_w):
        raise ValueError("Missing required carrier capability binding field.")

    now = int(time.time())
    exp = now + max(1, int(ttl_sec))
    tok_nonce = nonce or base64.urlsafe_b64encode(secrets.token_bytes(12)).decode("ascii").rstrip("=")
    bhash = compute_carrier_binding_hash(
        tenant_id=clean_t,
        carrier=clean_c,
        call_sid=clean_s,
        account_sid=clean_a,
        fencing_generation=int(fencing_generation),
        edge_session_id=clean_e,
        worker_id=clean_w,
        expected_stream_sid=clean_m,
        session_id=clean_sess,
    )
    flags = (1 if clean_a else 0) | (2 if clean_m else 0) | (4 if clean_sess else 0)
    wire_obj: Dict[str, Any] = {
        "t": clean_t,
        "h": bhash,
        "f": flags,
        "n": tok_nonce,
        "x": exp,
    }
    raw = json.dumps(wire_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig_raw = hmac.new(clean_secret.encode("utf-8"), b"ncap1." + body.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig_raw).decode("ascii").rstrip("=")
    token = f"{body}.{sig_b64}"
    payload = CarrierCapabilityPayload(
        tenant_id=clean_t,
        nonce=tok_nonce,
        exp=exp,
        binding_hash=bhash,
        require_account_sid=bool(clean_a),
        require_stream_sid=bool(clean_m),
        require_session_id=bool(clean_sess),
        carrier=clean_c,
        call_sid=clean_s,
        account_sid=clean_a,
        fencing_generation=int(fencing_generation),
        edge_session_id=clean_e,
        worker_id=clean_w,
        expected_stream_sid=clean_m or None,
        session_id=clean_sess,
    )
    return token, payload


def verify_carrier_capability_token(
    *,
    secret: str,
    token: str,
    now_ts: Optional[float] = None,
) -> Optional[CarrierCapabilityPayload]:
    """Verifies compact carrier capability HMAC signature (ncap1 domain) and expiry."""
    if not secret or not token or "." not in token:
        return None
    try:
        body, sig_b64 = token.split(".", 1)
        expected_raw = hmac.new(secret.encode("utf-8"), b"ncap1." + body.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_raw).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_b64):
            return None
        pad = "=" * ((4 - len(body) % 4) % 4)
        obj = json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
        now = float(now_ts if now_ts is not None else time.time())
        if int(obj["x"]) <= now:
            return None
        flags = int(obj.get("f", 0))
        return CarrierCapabilityPayload(
            tenant_id=str(obj["t"]),
            nonce=str(obj["n"]),
            exp=int(obj["x"]),
            binding_hash=str(obj["h"]),
            require_account_sid=bool(flags & 1),
            require_stream_sid=bool(flags & 2),
            require_session_id=bool(flags & 4),
        )
    except Exception:
        return None


def record_and_mint_edge_authorization(
    repo: Any,
    *,
    secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    fencing_generation: int,
    edge_session_id: str,
    worker_id: str,
    ttl_sec: float = 30.0,
) -> Tuple[str, EdgeAuthorizationPayload]:
    """Atomically stores one-time nonce in durable repo BEFORE returning the signed internal token."""
    token, claims = mint_edge_authorization_token(
        secret=secret,
        tenant_id=tenant_id,
        carrier=carrier,
        call_sid=call_sid,
        fencing_generation=fencing_generation,
        edge_session_id=edge_session_id,
        worker_id=worker_id,
        ttl_sec=ttl_sec,
    )
    ok, err = repo.record_edge_authorization(
        claims.tenant_id,
        claims.nonce,
        edge_session_id=claims.edge_session_id,
        carrier=claims.carrier,
        call_sid=claims.call_sid,
        fencing_generation=claims.fencing_generation,
        worker_id=claims.worker_id,
        expires_at=float(claims.exp),
    )
    if not ok:
        raise EdgeAuthorizationError(err or "EDGE_AUTH_PERSISTENCE_FAILED")
    return token, claims


def issue_edge_internal_worker_token(
    repo: Any,
    *,
    secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    edge_session_id: str,
    worker_id: str,
    fencing_generation: int,
    ttl_sec: float = 30.0,
) -> Tuple[str, EdgeAuthorizationPayload]:
    """
    Validates an existing edge session + stream reservation for a specific
    worker/generation, then mints and nonce-records a one-time internal
    worker token (EDGE-GAP-1 D1). Fails closed with `EdgeAuthorizationError`
    on any binding mismatch; callers must not fall back to minting without
    the repo checks. The returned token is the only credential the worker
    presents to `/edge/v1/internal/stream` (Authorization header).
    """
    ok_sess, sess_err = repo.validate_edge_session(
        tenant_id,
        carrier,
        call_sid,
        edge_session_id=edge_session_id,
        worker_id=worker_id,
        expected_generation=int(fencing_generation),
    )
    if not ok_sess:
        raise EdgeAuthorizationError(sess_err or "Edge session inactive or superseded")
    res_rec = repo.get_stream_reservation(tenant_id, carrier, call_sid)
    if (
        res_rec is None
        or res_rec.owner_id != worker_id
        or int(res_rec.fencing_generation) != int(fencing_generation)
        or res_rec.takeover_state
        not in (
            TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,
            TakeoverState.ACTIVE_NEW.value,
        )
    ):
        raise EdgeAuthorizationError("RESERVATION_TAKEOVER_NOT_AUTHORIZED")
    return record_and_mint_edge_authorization(
        repo,
        secret=secret,
        tenant_id=tenant_id,
        carrier=carrier,
        call_sid=call_sid,
        fencing_generation=int(fencing_generation),
        edge_session_id=edge_session_id,
        worker_id=worker_id,
        ttl_sec=ttl_sec,
    )


def record_and_mint_carrier_capability(
    repo: Any,
    *,
    secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    account_sid: str,
    fencing_generation: int,
    edge_session_id: str,
    worker_id: str,
    expected_stream_sid: Optional[str] = None,
    session_id: Optional[str] = None,
    ttl_sec: float = 30.0,
) -> Tuple[str, CarrierCapabilityPayload]:
    """Atomically stores carrier capability nonce in durable repo BEFORE returning signed token."""
    token, claims = mint_carrier_capability_token(
        secret=secret,
        tenant_id=tenant_id,
        carrier=carrier,
        call_sid=call_sid,
        account_sid=account_sid,
        fencing_generation=fencing_generation,
        edge_session_id=edge_session_id,
        worker_id=worker_id,
        expected_stream_sid=expected_stream_sid,
        session_id=session_id,
        ttl_sec=ttl_sec,
    )
    ok, err = repo.record_edge_authorization(
        claims.tenant_id,
        claims.nonce,
        edge_session_id=claims.edge_session_id,
        carrier=claims.carrier,
        call_sid=claims.call_sid,
        fencing_generation=claims.fencing_generation,
        worker_id=claims.worker_id,
        expires_at=float(claims.exp),
    )
    if not ok:
        raise EdgeAuthorizationError(err or "CARRIER_CAPABILITY_PERSISTENCE_FAILED")
    return token, claims


class InboundProvisionError(RuntimeError):
    """Fail-closed error during durable inbound reservation / edge-session / capability provisioning."""

    def __init__(self, message: str, *, status_code: int = 503, error_code: str = "ERR_INBOUND_PROVISION_FAILED"):
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_code = str(error_code)


@dataclass
class InboundProvisionResult:
    tenant_id: str
    carrier: str
    call_sid: str
    reservation: Any
    edge_session: Any
    carrier_capability: str
    capability_claims: CarrierCapabilityPayload
    _repo: Any = field(repr=False)
    _rolled_back: bool = False

    def rollback(self, reason: str = "INBOUND_PROVISION_ROLLBACK") -> None:
        """Atomically revokes minted capability, closes edge session, and releases reservation."""
        if self._rolled_back:
            return
        self._rolled_back = True
        try:
            self._repo.revoke_edge_authorizations(self.tenant_id, self.carrier, self.call_sid)
        except Exception:
            pass
        try:
            self._repo.mark_edge_socket_closed(
                self.tenant_id,
                self.carrier,
                self.call_sid,
                edge_session_id=self.edge_session.edge_session_id,
                reason=reason,
            )
        except Exception:
            pass
        try:
            self._repo.release_stream_reservation(
                self.tenant_id,
                self.carrier,
                self.call_sid,
                owner_id=self.reservation.owner_id,
                expected_generation=int(self.reservation.fencing_generation),
            )
        except Exception:
            pass


def provision_inbound_carrier_edge_session(
    repo: Any,
    *,
    edge_auth_secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    account_sid: str,
    edge_node_id: str,
    livekit_room: str,
    worker_id: Optional[str] = None,
    edge_session_id: Optional[str] = None,
    session_ttl_sec: float = 60.0,
    capability_ttl_sec: float = 30.0,
    cap_persist_timeout_sec: float = 2.0,
    require_takeover_eviction: Optional[bool] = None,
    cap_minter: Optional[Callable[..., Tuple[str, CarrierCapabilityPayload]]] = None,
) -> InboundProvisionResult:
    """
    Executes fail-closed durable inbound provisioning in strict order:
      1. Validate call/tenant/secret prerequisites
      2. Acquire durable exclusive stream reservation (assigns owner_id, fencing_generation, reservation_id)
      3. Acquire durable carrier edge session bound to (owner_id, fencing_generation)
      4. Persist and mint one-time `nexus_cap` bound to all session, reservation, edge, and account fields
      5. Reconcile / rollback all state on any error or timeout so zero dangling capability remains
    """
    clean_t = (tenant_id or "").strip()
    clean_c = (carrier or "").strip().lower()
    clean_sid = (call_sid or "").strip()
    if not clean_t or not clean_c or not clean_sid or clean_sid in ("unknown-sid", "unknown-exotel-sid"):
        raise InboundProvisionError(
            "Missing valid carrier CallSid or tenant_id.",
            status_code=400,
            error_code="ERR_MISSING_CALL_METADATA",
        )
    if len((edge_auth_secret or "").strip()) < 16:
        raise InboundProvisionError(
            "Carrier edge authorization secret is unconfigured.",
            status_code=503,
            error_code="ERR_EDGE_AUTH_UNCONFIGURED",
        )
    if repo is None or not (
        hasattr(repo, "acquire_stream_reservation")
        and hasattr(repo, "acquire_edge_session")
        and hasattr(repo, "record_edge_authorization")
    ):
        raise InboundProvisionError(
            "Durable telephony repository is required for inbound edge provisioning.",
            status_code=503,
            error_code="ERR_TELEPHONY_REPO_UNAVAILABLE",
        )

    eff_worker = worker_id or f"wrk-in-{uuid.uuid4().hex[:12]}"
    eff_edge_sid = edge_session_id or f"es-in-{uuid.uuid4().hex[:16]}"

    res_ok, reservation, res_err = repo.acquire_stream_reservation(
        tenant_id=clean_t,
        carrier=clean_c,
        call_sid=clean_sid,
        owner_id=eff_worker,
        ttl_sec=session_ttl_sec,
        livekit_room=livekit_room,
        require_takeover_eviction=require_takeover_eviction,
    )
    if not res_ok or reservation is None:
        is_conflict = "CONFLICT" in str(res_err or "")
        raise InboundProvisionError(
            "Unable to reserve exclusive carrier call session.",
            status_code=409 if is_conflict else 503,
            error_code="ERR_RESERVATION_CONFLICT" if is_conflict else "ERR_RESERVATION_UNAVAILABLE",
        )

    edge_rec = None
    try:
        edge_ok, edge_rec, edge_err = repo.acquire_edge_session(
            clean_t,
            clean_c,
            clean_sid,
            edge_session_id=eff_edge_sid,
            edge_node_id=edge_node_id,
            owner_worker_id=reservation.owner_id,
            fencing_generation=int(reservation.fencing_generation),
            ttl_sec=session_ttl_sec,
        )
        if not edge_ok or edge_rec is None:
            is_conflict = "EXISTS" in str(edge_err or "") or "NOT_CONFIRMED_CLOSED" in str(edge_err or "")
            raise InboundProvisionError(
                "Unable to reserve carrier edge session.",
                status_code=409 if is_conflict else 503,
                error_code="ERR_EDGE_SESSION_CONFLICT" if is_conflict else "ERR_EDGE_SESSION_UNAVAILABLE",
            )

        minter_fn = cap_minter or record_and_mint_carrier_capability
        t0 = time.monotonic()
        cap_tok, cap_claims = minter_fn(
            repo,
            secret=edge_auth_secret,
            tenant_id=clean_t,
            carrier=clean_c,
            call_sid=clean_sid,
            account_sid=(account_sid or "").strip(),
            fencing_generation=int(reservation.fencing_generation),
            edge_session_id=edge_rec.edge_session_id,
            worker_id=reservation.owner_id,
            session_id=reservation.reservation_id,
            ttl_sec=capability_ttl_sec,
        )
        if (time.monotonic() - t0) > float(cap_persist_timeout_sec):
            raise TimeoutError("Capability persistence exceeded bounded budget.")
        return InboundProvisionResult(
            tenant_id=clean_t,
            carrier=clean_c,
            call_sid=clean_sid,
            reservation=reservation,
            edge_session=edge_rec,
            carrier_capability=cap_tok,
            capability_claims=cap_claims,
            _repo=repo,
        )
    except Exception as exc:
        try:
            repo.revoke_edge_authorizations(clean_t, clean_c, clean_sid)
        except Exception:
            pass
        if edge_rec is not None:
            try:
                repo.mark_edge_socket_closed(
                    clean_t,
                    clean_c,
                    clean_sid,
                    edge_session_id=edge_rec.edge_session_id,
                    reason=f"INBOUND_PROVISION_{type(exc).__name__}",
                )
            except Exception:
                pass
        try:
            repo.release_stream_reservation(
                clean_t,
                clean_c,
                clean_sid,
                owner_id=reservation.owner_id,
                expected_generation=int(reservation.fencing_generation),
            )
        except Exception:
            pass
        if isinstance(exc, InboundProvisionError):
            raise
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            raise InboundProvisionError(
                "Capability provisioning timed out; session rolled back fail-closed.",
                status_code=504,
                error_code="ERR_CAPABILITY_PROVISION_TIMEOUT",
            ) from exc
        raise InboundProvisionError(
            "Capability provisioning failed closed.",
            status_code=503,
            error_code="ERR_CAPABILITY_PROVISION_FAILED",
        ) from exc


def extract_header_only_edge_token(websocket: WebSocket) -> Tuple[Optional[str], Optional[str]]:
    """
    Extracts internal edge authorization token strictly from headers.
    Explicitly rejects any token supplied in URL query parameters (`?token=...` or `?auth=...`).
    """
    q = websocket.query_params
    for forbidden_key in _FORBIDDEN_QUERY_SECRET_KEYS:
        if forbidden_key in q:
            return None, "QUERY_TOKEN_PROHIBITED"
    auth_hdr = (websocket.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok:
            return tok, None
    x_tok = (websocket.headers.get("x-nexus-edge-auth") or "").strip()
    if x_tok:
        return x_tok, None
    return None, "MISSING_HEADER_AUTHORIZATION"


def reconstruct_ws_external_url(websocket: WebSocket, trusted_proxies: TrustedProxyConfig) -> str:
    """
    Reconstructs public WebSocket URL (`wss://` or `ws://`) for Twilio handshake validation.
    Ignores `X-Forwarded-Proto` / `X-Forwarded-Host` unless the immediate TCP peer belongs to `trusted_proxies`.
    """
    raw_url = str(websocket.url)
    peer_ip = websocket.client.host if websocket.client else None
    headers_lower = {k.lower(): v for k, v in websocket.headers.items()}
    has_fwd = "x-forwarded-proto" in headers_lower or "x-forwarded-host" in headers_lower
    if not has_fwd:
        return raw_url
    if not trusted_proxies.is_trusted_peer(peer_ip):
        logger.warning("SECURITY: Untrusted peer '%s' sent forwarded headers on WS handshake; ignoring.", peer_ip)
        return raw_url
    proto = headers_lower.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    host = headers_lower.get("x-forwarded-host", "").split(",")[0].strip()
    proto_map = {"https": "wss", "wss": "wss", "http": "ws", "ws": "ws"}
    ws_proto = proto_map.get(proto)
    if not ws_proto or not host or any(c.isspace() for c in host):
        return raw_url
    parsed = urlparse(raw_url)
    suffix = parsed.path or "/"
    if parsed.query:
        suffix = f"{suffix}?{parsed.query}"
    return f"{ws_proto}://{host}{suffix}"


def validate_twilio_ws_handshake(
    *,
    websocket: WebSocket,
    auth_token: str,
    trusted_proxies: TrustedProxyConfig,
) -> Tuple[bool, str]:
    """
    Validates `X-Twilio-Signature` on Twilio Media Streams WebSocket upgrade using the official
    Twilio `RequestValidator` (when installed) or verified `TwilioRequestValidator`.
    Never logs signatures or Auth Tokens.
    """
    sig = (websocket.headers.get("x-twilio-signature") or "").strip()
    if not sig:
        return False, "TWILIO_SIGNATURE_MISSING"
    if not auth_token:
        return False, "TWILIO_AUTH_TOKEN_UNAVAILABLE"
    ext_url = reconstruct_ws_external_url(websocket, trusted_proxies)
    try:
        from twilio.request_validator import RequestValidator as OfficialTwilioValidator  # type: ignore

        ok = bool(OfficialTwilioValidator(auth_token).validate(ext_url, {}, sig))
    except ImportError:
        ok = bool(TwilioRequestValidator(auth_token).validate(ext_url, {}, sig))
    return (ok, "OK" if ok else "INVALID_TWILIO_SIGNATURE")


def _make_control_auth_header(control_secret: str, body_bytes: bytes) -> str:
    ts = str(int(time.time()))
    mac = hmac.new(control_secret.encode("utf-8"), ts.encode("ascii") + b"." + body_bytes, hashlib.sha256).hexdigest()
    return f"{ts}.{mac}"


def _verify_control_auth_header(control_secret: str, header_val: Optional[str], body_bytes: bytes, *, max_skew_sec: float = 30.0) -> bool:
    if not control_secret or not header_val or "." not in header_val:
        return False
    try:
        ts_raw, sig = header_val.split(".", 1)
        ts = int(ts_raw)
        if abs(time.time() - ts) > max_skew_sec:
            return False
        expected = hmac.new(control_secret.encode("utf-8"), ts_raw.encode("ascii") + b"." + body_bytes, hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


@dataclass
class ActiveEdgeHandle:
    tenant_id: str
    carrier: str
    call_sid: str
    edge_session_id: str
    fencing_generation: int
    egress_gate: CarrierEgressGate
    carrier_ws: Optional[WebSocket] = None
    internal_ws: Optional[WebSocket] = None
    handler: Any = None
    auth_state: CarrierAuthState = CarrierAuthState.AUTHENTICATED
    revoked: bool = False
    revoked_reason: Optional[str] = None
    closed_event: asyncio.Event = field(default_factory=asyncio.Event)
    inbound_seq: int = 0
    outbound_last_seq: int = 0
    dropped_inbound_frames: int = 0
    dropped_outbound_frames: int = 0
    inbound_queue: Deque[bytes] = field(default_factory=lambda: collections.deque(maxlen=250))
    frame_latencies_ms: List[float] = field(default_factory=list)
    disclosure_satisfied: bool = False
    recording_consent_granted: bool = False
    inbound_drain_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def is_inbound_capture_permitted(self) -> bool:
        return bool(
            not self.revoked
            and self.egress_gate.is_active
            and self.disclosure_satisfied
            and self.recording_consent_granted
        )

    def apply_consent_gate_message(self, msg: Any) -> bool:
        """Strictly validates and applies an internal consent_gate message; fails closed on malformed inputs."""
        if not isinstance(msg, dict):
            self.disclosure_satisfied = False
            self.recording_consent_granted = False
            self.inbound_queue.clear()
            return False
        disc = msg.get("disclosure_satisfied")
        cons = msg.get("recording_consent_granted")
        if not isinstance(disc, bool) or not isinstance(cons, bool):
            self.disclosure_satisfied = False
            self.recording_consent_granted = False
            self.inbound_queue.clear()
            return False
        self.disclosure_satisfied = disc
        self.recording_consent_granted = cons
        if not self.is_inbound_capture_permitted():
            self.inbound_queue.clear()
        return True


class CarrierMediaEdge:
    """
    Trusted carrier WebSocket media edge owning carrier sockets independently of voice workers.
    Enforces atomic send-task tracking (`CarrierEgressGate`) and carrier-native authentication
    (`Twilio` X-Twilio-Signature + `start.customParameters`; `Exotel` `connected`/`start.custom_parameters`
    with bounded pre-auth timeout).
    """

    def __init__(
        self,
        *,
        repo: Any,
        edge_node_id: str,
        edge_auth_secret: str,
        control_secret: str,
        expected_account_sid: Optional[str] = None,
        twilio_auth_token: Optional[str] = None,
        twilio_auth_token_resolver: Optional[Callable[[str], Optional[str]]] = None,
        trusted_proxies: Optional[TrustedProxyConfig] = None,
        pre_auth_timeout_sec: float = 3.0,
        sample_rate: int = 16000,
        max_queue_frames: int = 250,
    ) -> None:
        self.repo = repo
        self.edge_node_id = edge_node_id
        self.edge_auth_secret = edge_auth_secret
        self.control_secret = control_secret
        self.expected_account_sid = expected_account_sid
        self.twilio_auth_token = twilio_auth_token
        self.twilio_auth_token_resolver = twilio_auth_token_resolver
        self.trusted_proxies = trusted_proxies or TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",))
        self.pre_auth_timeout_sec = float(pre_auth_timeout_sec)
        self.sample_rate = sample_rate
        self.max_queue_frames = max_queue_frames
        self._sessions_by_key: Dict[Tuple[str, str, str], ActiveEdgeHandle] = {}
        self._sessions_by_id: Dict[str, ActiveEdgeHandle] = {}
        self._lock = asyncio.Lock()
        # EDGE-GAP-1 D4: last accepted outbound seq per edge session, kept
        # across handle recreation within this edge process so replay
        # protection survives a carrier-socket reconnect that recreates the
        # handle object. (Durable cross-restart persistence would require a
        # schema change — deferred decision.)
        self._last_outbound_seq_by_session: Dict[str, int] = {}

    def get_active_handle(self, edge_session_id: str) -> Optional[ActiveEdgeHandle]:
        return self._sessions_by_id.get(edge_session_id)

    def _resolve_twilio_auth_token(self, call_sid: str) -> Optional[str]:
        if self.twilio_auth_token_resolver is not None:
            tok = self.twilio_auth_token_resolver(call_sid)
            if tok:
                return tok
        return self.twilio_auth_token

    async def revoke_and_close_session(
        self,
        *,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        edge_session_id: Optional[str] = None,
        below_generation: Optional[int] = None,
        reason: str = "GENERATION_SUPERSEDED",
        drain_timeout_sec: float = 1.5,
        close_timeout_sec: float = 1.5,
    ) -> Dict[str, Any]:
        """
        Atomically revokes matching carrier sockets with strict lifecycle:
          ACTIVE -> REVOKING -> SENDS_DRAINED -> SOCKET_CLOSED -> REVOKED
        Waits for all admitted in-flight sends before closing WebSockets and surfaces drain failures cleanly.
        """
        t0 = time.perf_counter()
        closed_ids: List[str] = []
        clean_carrier = carrier.strip().lower()
        revocation_reports: List[Dict[str, Any]] = []
        all_clean_drain = True

        async with self._lock:
            candidates: List[ActiveEdgeHandle] = []
            for h in list(self._sessions_by_id.values()):
                if h.tenant_id == tenant_id and h.carrier == clean_carrier and h.call_sid == call_sid:
                    if edge_session_id and h.edge_session_id != edge_session_id:
                        continue
                    if below_generation is not None and h.fencing_generation >= int(below_generation):
                        continue
                    candidates.append(h)

            for h in candidates:
                h.revoked = True
                h.revoked_reason = reason
                # D.6.3 EDGE-CG-05: revocation must immediately drop queued
                # inbound audio and close the consent gate, not merely flag
                # the handle revoked while media remains buffered.
                h.disclosure_satisfied = False
                h.recording_consent_granted = False
                h.inbound_queue.clear()
                if h.handler is not None:
                    try:
                        h.handler.is_stopped = True
                    except Exception:
                        pass

        for h in candidates:
            async def _close_sockets(handle: ActiveEdgeHandle = h) -> None:
                for ws_obj in (handle.carrier_ws, handle.internal_ws):
                    if ws_obj is not None:
                        try:
                            await asyncio.wait_for(ws_obj.close(code=1008, reason=reason), timeout=close_timeout_sec)
                        except Exception:
                            pass
                if handle.carrier_ws is not None:
                    await asyncio.wait_for(handle.closed_event.wait(), timeout=close_timeout_sec)

            rep = await h.egress_gate.revoke_and_drain(
                close_fn=_close_sockets,
                reason=reason,
                drain_timeout_sec=drain_timeout_sec,
                close_timeout_sec=close_timeout_sec,
            )
            revocation_reports.append({
                "edge_session_id": h.edge_session_id,
                "clean_drain": rep.clean_drain,
                "drain_timed_out": rep.drain_timed_out,
                "drain_errors": list(rep.drain_errors),
                "in_flight_at_fence": rep.in_flight_at_fence,
                "states_observed": list(rep.states_observed),
                "drain_duration_ms": rep.drain_duration_ms,
            })
            if not rep.clean_drain:
                all_clean_drain = False
            if not rep.closed_confirmed:
                return {
                    "closed_confirmed": False,
                    "clean_drain": all_clean_drain,
                    "error": "CARRIER_SOCKET_CLOSE_TIMEOUT",
                    "edge_session_id": h.edge_session_id,
                    "reports": revocation_reports,
                }
            self.repo.mark_edge_socket_closed(
                tenant_id, clean_carrier, call_sid, edge_session_id=h.edge_session_id, reason=reason
            )
            closed_ids.append(h.edge_session_id)
            self._last_outbound_seq_by_session.pop(h.edge_session_id, None)

        if edge_session_id and edge_session_id not in closed_ids:
            db_rec = self.repo.get_edge_session(tenant_id, clean_carrier, call_sid)
            if db_rec and db_rec.edge_session_id == edge_session_id and db_rec.edge_node_id == self.edge_node_id:
                self.repo.mark_edge_socket_closed(
                    tenant_id, clean_carrier, call_sid, edge_session_id=edge_session_id, reason=reason
                )
                closed_ids.append(edge_session_id)

        self.repo.revoke_edge_authorizations(tenant_id, clean_carrier, call_sid, below_generation=below_generation)
        self.repo.record_edge_audit_event(
            tenant_id,
            clean_carrier,
            call_sid,
            edge_session_id=edge_session_id,
            fencing_generation=below_generation,
            event_type="EDGE_SESSION_REVOKED",
            detail=f"closed={closed_ids} clean_drain={all_clean_drain} reason={reason}",
        )
        return {
            "closed_confirmed": True,
            "clean_drain": all_clean_drain,
            "closed_edge_session_ids": closed_ids,
            "reports": revocation_reports,
            "socket_closed_at": time.time(),
            "fence_latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    async def send_outbound_carrier_frame(
        self,
        handle: ActiveEdgeHandle,
        pcm_bytes: bytes,
        *,
        source_rate: int = 16000,
    ) -> Tuple[bool, Optional[str]]:
        """
        Edge-resident outbound media gate. Rejects outbound egress immediately if `CarrierEgressGate`
        is non-ACTIVE or if the durable DB record has been revoked/superseded.
        """
        if not handle.egress_gate.is_active or handle.revoked or handle.closed_event.is_set() or handle.carrier_ws is None:
            return False, handle.revoked_reason or f"EDGE_GATE_{handle.egress_gate.state.value}"

        db_rec = self.repo.get_edge_session(handle.tenant_id, handle.carrier, handle.call_sid)
        if (
            db_rec is None
            or db_rec.edge_session_id != handle.edge_session_id
            or db_rec.state != "ACTIVE"
            or not db_rec.socket_open
            or int(db_rec.fencing_generation) != int(handle.fencing_generation)
        ):
            handle.revoked = True
            handle.revoked_reason = "EDGE_DB_SESSION_INVALIDATED"
            await self.revoke_and_close_session(
                tenant_id=handle.tenant_id,
                carrier=handle.carrier,
                call_sid=handle.call_sid,
                edge_session_id=handle.edge_session_id,
                reason="EDGE_DB_SESSION_INVALIDATED",
            )
            return False, "EDGE_DB_SESSION_INVALIDATED"

        t0 = time.perf_counter()
        payload = await handle.handler.send_media(pcm_bytes, source_rate=source_rate)
        handle.frame_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        if not payload:
            return False, "HANDLER_REJECTED_OR_STOPPED"
        return True, None


def create_carrier_edge_app(edge: CarrierMediaEdge) -> FastAPI:
    """Builds the FastAPI/ASGI service for the Trusted Carrier Media Edge."""
    edge_app = FastAPI(title="Nexus Trusted Carrier Media Edge", version="3B.2.9")
    edge_app.state.carrier_edge = edge

    @edge_app.get("/edge/v1/health")
    def edge_health() -> Dict[str, Any]:
        return {"status": "ok", "edge_node_id": edge.edge_node_id}

    @edge_app.post("/edge/v1/control/sessions/revoke")
    async def control_revoke_session(request: Request) -> Dict[str, Any]:
        raw_body = await request.body()
        if not _verify_control_auth_header(edge.control_secret, request.headers.get("x-nexus-control-auth"), raw_body):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid control-plane authentication.")
        body = json.loads(raw_body.decode("utf-8"))
        res = await edge.revoke_and_close_session(
            tenant_id=str(body["tenant_id"]),
            carrier=str(body["carrier"]),
            call_sid=str(body["call_sid"]),
            edge_session_id=body.get("edge_session_id"),
            below_generation=body.get("below_generation"),
            reason=str(body.get("reason") or "GENERATION_SUPERSEDED"),
            drain_timeout_sec=float(body.get("drain_timeout_sec", 1.5)),
            close_timeout_sec=float(body.get("close_timeout_sec", 1.5)),
        )
        if not res.get("closed_confirmed"):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=res)
        return res

    @edge_app.get("/edge/v1/control/sessions/status")
    async def control_session_status(
        request: Request,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        edge_session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        query_sig = request.headers.get("x-nexus-control-auth")
        if not _verify_control_auth_header(
            edge.control_secret, query_sig, f"{tenant_id}|{carrier}|{call_sid}".encode("utf-8")
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid control-plane authentication.")
        handle = edge.get_active_handle(edge_session_id) if edge_session_id else None
        db_rec = edge.repo.get_edge_session(tenant_id, carrier, call_sid)
        return {
            "in_memory_present": handle is not None,
            "in_memory_revoked": bool(handle.revoked) if handle else None,
            "egress_gate_state": handle.egress_gate.state.value if handle else None,
            "carrier_ws_closed": bool(handle.closed_event.is_set()) if handle else True,
            "db_state": db_rec.state if db_rec else None,
            "db_socket_open": db_rec.socket_open if db_rec else False,
            "db_fencing_generation": db_rec.fencing_generation if db_rec else None,
        }

    async def _carrier_ws_endpoint(websocket: WebSocket, carrier: str, call_sid: str) -> None:
        if carrier not in ("twilio", "exotel"):
            await websocket.close(code=1008, reason="UNSUPPORTED_CARRIER")
            return

        # 1. Prohibit secret/capability tokens in URL query strings for BOTH carriers!
        for qk in websocket.query_params:
            if qk.lower() in _FORBIDDEN_QUERY_SECRET_KEYS:
                await websocket.close(code=1008, reason="QUERY_TOKEN_PROHIBITED")
                return

        # 2. Carrier-specific handshake step BEFORE accepting WS
        if carrier == "twilio":
            tw_auth_token = edge._resolve_twilio_auth_token(call_sid)
            ok_sig, sig_err = validate_twilio_ws_handshake(
                websocket=websocket,
                auth_token=tw_auth_token or "",
                trusted_proxies=edge.trusted_proxies,
            )
            if not ok_sig:
                # Generic close reason: do not expose whether tenant/call exists
                logger.warning("Twilio WS handshake rejected (%s): %s", call_sid, sig_err)
                await websocket.close(code=1008, reason="CARRIER_HANDSHAKE_REJECTED")
                return

        # 3. Accept WebSocket strictly into pre-authentication quarantine (`CONNECTED_UNAUTHENTICATED`)
        await websocket.accept()
        auth_state = CarrierAuthState.CONNECTED_UNAUTHENTICATED
        deadline = time.monotonic() + edge.pre_auth_timeout_sec
        connected_seen = False
        connected_ack_payload: Optional[Dict[str, Any]] = None
        handle: Optional[ActiveEdgeHandle] = None
        claims: Optional[CarrierCapabilityPayload] = None

        async def _recv_pre_auth_json() -> Optional[Dict[str, Any]]:
            rem = deadline - time.monotonic()
            if rem <= 0:
                await websocket.close(code=1008, reason="PRE_AUTH_TIMEOUT")
                return None
            try:
                raw_txt = await asyncio.wait_for(websocket.receive_text(), timeout=rem)
            except asyncio.TimeoutError:
                await websocket.close(code=1008, reason="PRE_AUTH_TIMEOUT")
                return None
            if len(raw_txt) > MAX_EDGE_FRAME_BYTES:
                await websocket.close(code=1009, reason="OVERSIZED_PRE_AUTH_FRAME")
                return None
            try:
                parsed = json.loads(raw_txt)
                if not isinstance(parsed, dict):
                    await websocket.close(code=1008, reason="MALFORMED_PRE_AUTH_FRAME")
                    return None
                return parsed
            except json.JSONDecodeError:
                await websocket.close(code=1008, reason="MALFORMED_PRE_AUTH_JSON")
                return None

        try:
            # Step A + B: Enforce `connected` -> `start` with capability before admitting ANY media
            while auth_state in (CarrierAuthState.CONNECTED_UNAUTHENTICATED, CarrierAuthState.START_RECEIVED):
                msg = await _recv_pre_auth_json()
                if msg is None:
                    auth_state = CarrierAuthState.REJECTED
                    return
                ev = msg.get("event")
                if not ev:
                    auth_state = CarrierAuthState.REJECTED
                    await websocket.close(code=1008, reason="MISSING_EVENT_FIELD")
                    return

                if ev == "connected":
                    if connected_seen:
                        auth_state = CarrierAuthState.REJECTED
                        await websocket.close(code=1008, reason="DUPLICATE_CONNECTED_REJECTED")
                        return
                    connected_seen = True
                    connected_ack_payload = {
                        "ack": "ok",
                        "event": "connected",
                        "protocol": msg.get("protocol", "Call"),
                        "version": msg.get("version", "1.0.0"),
                    }
                    await websocket.send_text(json.dumps(connected_ack_payload))
                    continue

                if ev != "start":
                    auth_state = CarrierAuthState.REJECTED
                    await websocket.close(code=1008, reason="MEDIA_OR_EVENT_BEFORE_START_REJECTED")
                    return

                if not connected_seen:
                    auth_state = CarrierAuthState.REJECTED
                    await websocket.close(code=1008, reason="START_BEFORE_CONNECTED_REJECTED")
                    return

                auth_state = CarrierAuthState.START_RECEIVED
                start_obj = msg.get("start") if isinstance(msg.get("start"), dict) else {}
                env_call_sid = str(
                    start_obj.get("callSid")
                    or start_obj.get("call_sid")
                    or msg.get("callSid")
                    or msg.get("call_sid")
                    or ""
                ).strip()
                env_account_sid = str(
                    start_obj.get("accountSid")
                    or start_obj.get("account_sid")
                    or msg.get("accountSid")
                    or ""
                ).strip()
                env_stream_sid = str(
                    msg.get("streamSid")
                    or msg.get("stream_sid")
                    or start_obj.get("streamSid")
                    or start_obj.get("stream_sid")
                    or ""
                ).strip()
                if carrier == "twilio":
                    custom_params = start_obj.get("customParameters") if isinstance(start_obj.get("customParameters"), dict) else {}
                else:
                    custom_params = (
                        start_obj.get("custom_parameters")
                        if isinstance(start_obj.get("custom_parameters"), dict)
                        else (msg.get("custom_parameters") if isinstance(msg.get("custom_parameters"), dict) else {})
                    )
                cap_token = str(custom_params.get("nexus_cap") or "").strip()

                claims = verify_carrier_capability_token(secret=edge.edge_auth_secret, token=cap_token)
                if not claims:
                    auth_state = CarrierAuthState.REJECTED
                    await websocket.close(code=1008, reason="CARRIER_SESSION_UNAUTHORIZED")
                    return

                # Strictly verify path, active edge session, & binding hash without enumerating existence
                edge_rec = edge.repo.get_edge_session(claims.tenant_id, carrier, call_sid)
                if edge_rec is None:
                    auth_state = CarrierAuthState.REJECTED
                    edge.repo.record_edge_audit_event(
                        claims.tenant_id, carrier, call_sid,
                        edge_session_id="",
                        fencing_generation=0,
                        event_type="EDGE_AUTH_REJECTED",
                        detail="EDGE_SESSION_MISSING",
                    )
                    await websocket.close(code=1008, reason="CARRIER_SESSION_UNAUTHORIZED")
                    return

                res_rec = edge.repo.get_stream_reservation(claims.tenant_id, carrier, call_sid)
                if (
                    res_rec is None
                    or res_rec.owner_id != edge_rec.owner_worker_id
                    or int(res_rec.fencing_generation) != int(edge_rec.fencing_generation)
                    or res_rec.state != "ACTIVE"
                    or float(res_rec.lease_expires_at) <= time.time()
                ):
                    auth_state = CarrierAuthState.REJECTED
                    edge.repo.record_edge_audit_event(
                        claims.tenant_id, carrier, call_sid,
                        edge_session_id=edge_rec.edge_session_id,
                        fencing_generation=int(edge_rec.fencing_generation),
                        event_type="EDGE_AUTH_REJECTED",
                        detail="RESERVATION_OWNER_OR_GENERATION_MISMATCH",
                    )
                    await websocket.close(code=1008, reason="CARRIER_SESSION_UNAUTHORIZED")
                    return

                mismatch_reason: Optional[str] = None
                if not env_call_sid or env_call_sid != call_sid:
                    mismatch_reason = "START_CALL_SID_MISMATCH"
                elif claims.require_account_sid and not env_account_sid:
                    mismatch_reason = "START_ACCOUNT_SID_MISSING"
                elif edge.expected_account_sid and env_account_sid != edge.expected_account_sid:
                    mismatch_reason = "EDGE_ACCOUNT_SID_MISMATCH"
                elif claims.require_stream_sid and not env_stream_sid:
                    mismatch_reason = "START_STREAM_SID_MISSING"
                else:
                    expected_hash = compute_carrier_binding_hash(
                        tenant_id=claims.tenant_id,
                        carrier=carrier,
                        call_sid=env_call_sid,
                        account_sid=(env_account_sid if claims.require_account_sid else ""),
                        fencing_generation=int(edge_rec.fencing_generation),
                        edge_session_id=edge_rec.edge_session_id,
                        worker_id=edge_rec.owner_worker_id,
                        expected_stream_sid=(env_stream_sid if claims.require_stream_sid else ""),
                        session_id=(res_rec.reservation_id if claims.require_session_id else ""),
                    )
                    if not hmac.compare_digest(expected_hash, claims.binding_hash):
                        mismatch_reason = "CAPABILITY_BINDING_MISMATCH"

                if mismatch_reason:
                    auth_state = CarrierAuthState.REJECTED
                    edge.repo.record_edge_audit_event(
                        claims.tenant_id, carrier, call_sid,
                        edge_session_id=edge_rec.edge_session_id,
                        fencing_generation=int(edge_rec.fencing_generation),
                        event_type="EDGE_AUTH_REJECTED",
                        detail=mismatch_reason,
                    )
                    await websocket.close(code=1008, reason="CARRIER_SESSION_UNAUTHORIZED")
                    return

                ok_sess, sess_err = edge.repo.validate_edge_session(
                    claims.tenant_id,
                    carrier,
                    call_sid,
                    edge_session_id=edge_rec.edge_session_id,
                    worker_id=edge_rec.owner_worker_id,
                    expected_generation=int(edge_rec.fencing_generation),
                )
                if not ok_sess:
                    auth_state = CarrierAuthState.REJECTED
                    edge.repo.record_edge_audit_event(
                        claims.tenant_id, carrier, call_sid,
                        edge_session_id=edge_rec.edge_session_id,
                        fencing_generation=int(edge_rec.fencing_generation),
                        event_type="EDGE_AUTH_REJECTED",
                        detail=str(sess_err or "EDGE_SESSION_REJECTED"),
                    )
                    await websocket.close(code=1008, reason="CARRIER_SESSION_UNAUTHORIZED")
                    return

                ok_cons, cons_err = edge.repo.consume_edge_authorization(
                    claims.tenant_id,
                    claims.nonce,
                    edge_session_id=edge_rec.edge_session_id,
                    carrier=carrier,
                    call_sid=call_sid,
                    fencing_generation=int(edge_rec.fencing_generation),
                    worker_id=edge_rec.owner_worker_id,
                )
                if not ok_cons:
                    auth_state = CarrierAuthState.REJECTED
                    await websocket.close(code=1008, reason="CARRIER_SESSION_UNAUTHORIZED")
                    return

                # Transition to AUTHENTICATED & attach tracked CarrierEgressGate
                async with edge._lock:
                    if edge_rec.edge_session_id in edge._sessions_by_id:
                        auth_state = CarrierAuthState.REJECTED
                        await websocket.close(code=1008, reason="DUPLICATE_EDGE_CARRIER_SOCKET")
                        return

                    async def _raw_ws_send(txt: str) -> None:
                        await websocket.send_text(txt)

                    gate = CarrierEgressGate(carrier=carrier, raw_sender=_raw_ws_send)

                    async def _tracked_carrier_send(txt: str) -> EgressSendResult:
                        return await gate.send_text(txt, operation="carrier_media")

                    def _enqueue_inbound(pcm_bytes: bytes) -> None:
                        if handle is None or not handle.is_inbound_capture_permitted():
                            return
                        if len(handle.inbound_queue) >= edge.max_queue_frames:
                            handle.dropped_inbound_frames += 1
                            handle.inbound_queue.popleft()
                        handle.inbound_queue.append(pcm_bytes)

                    if carrier == "twilio":
                        handler: Any = TwilioMediaStreamHandler(
                            expected_account_sid=(env_account_sid if claims.require_account_sid else "") or edge.expected_account_sid,
                            expected_call_sid=call_sid,
                            websocket_sender=_tracked_carrier_send,
                            on_audio_frame=_enqueue_inbound,
                            target_sample_rate=edge.sample_rate,
                        )
                    else:
                        handler = ExotelVoiceStreamHandler(
                            sample_rate=edge.sample_rate,
                            websocket_sender=_tracked_carrier_send,
                            on_audio_frame=_enqueue_inbound,
                            expected_call_sid=call_sid,
                        )

                    handle = ActiveEdgeHandle(
                        tenant_id=claims.tenant_id,
                        carrier=carrier,
                        call_sid=call_sid,
                        edge_session_id=edge_rec.edge_session_id,
                        fencing_generation=int(edge_rec.fencing_generation),
                        egress_gate=gate,
                        carrier_ws=websocket,
                        handler=handler,
                        auth_state=CarrierAuthState.AUTHENTICATED,
                        inbound_queue=collections.deque(maxlen=edge.max_queue_frames),
                    )
                    edge._sessions_by_key[(claims.tenant_id, carrier, call_sid)] = handle
                    edge._sessions_by_id[edge_rec.edge_session_id] = handle

                # Replay `connected` and `start` through the authenticated handler (never logging custom params)
                await handler.handle_message(json.dumps({"event": "connected"}))
                start_res = await handler.handle_message(json.dumps(msg))
                if start_res.get("status") != "ok":
                    auth_state = CarrierAuthState.REJECTED
                    await websocket.close(code=1008, reason="CARRIER_SESSION_UNAUTHORIZED")
                    return

                auth_state = CarrierAuthState.AUTHENTICATED
                edge.repo.record_edge_audit_event(
                    claims.tenant_id, carrier, call_sid,
                    edge_session_id=edge_rec.edge_session_id,
                    fencing_generation=int(edge_rec.fencing_generation),
                    event_type="CARRIER_WS_AUTHENTICATED",
                    detail=f"edge_node={edge.edge_node_id}",
                )
                await websocket.send_text(json.dumps({"ack": "ok", "event": "start"}))
                break

            # Step C: Authenticated Media & Lifecycle Loop
            assert handle is not None and claims is not None
            while not handle.revoked and handle.egress_gate.is_active:
                raw_msg = await websocket.receive_text()
                if len(raw_msg) > MAX_EDGE_FRAME_BYTES * 2:
                    await websocket.close(code=1009, reason="OVERSIZED_CARRIER_FRAME")
                    break
                res = await handle.handler.handle_message(raw_msg)
                if res.get("error") == "DUPLICATE_START_REJECTED":
                    await websocket.send_text(json.dumps({"ack": "error", "event": "start", "error": "DUPLICATE_START_REJECTED"}))
                    await websocket.close(code=1008, reason="DUPLICATE_START_REJECTED")
                    break
                if res.get("event") == "media" and res.get("status") == "ok":
                    if handle.auth_state != CarrierAuthState.MEDIA_ADMITTED:
                        handle.auth_state = CarrierAuthState.MEDIA_ADMITTED

                async with handle.inbound_drain_lock:
                    if not handle.is_inbound_capture_permitted():
                        handle.inbound_queue.clear()
                    while handle.inbound_queue and handle.internal_ws is not None and handle.is_inbound_capture_permitted():
                        pcm = handle.inbound_queue.popleft()
                        handle.inbound_seq += 1
                        frame_msg = json.dumps({
                            "msg_type": "audio",
                            "edge_session_id": handle.edge_session_id,
                            "generation": handle.fencing_generation,
                            "seq": handle.inbound_seq,
                            "sample_rate": edge.sample_rate,
                            "encoding": "pcm16",
                            "payload_b64": base64.b64encode(pcm).decode("ascii"),
                        })
                        try:
                            await handle.internal_ws.send_text(frame_msg)
                        except Exception:
                            break
                if res.get("event") == "stop":
                    if handle.internal_ws is not None:
                        try:
                            await handle.internal_ws.send_text(json.dumps({
                                "msg_type": "stop",
                                "edge_session_id": handle.edge_session_id,
                                "generation": handle.fencing_generation,
                                "seq": handle.inbound_seq + 1,
                            }))
                        except Exception:
                            pass
                    await websocket.send_text(json.dumps({"ack": "ok", "event": "stop"}))
                    break
                elif res.get("event") == "dtmf" and handle.internal_ws is not None:
                    try:
                        await handle.internal_ws.send_text(json.dumps({
                            "msg_type": "dtmf",
                            "edge_session_id": handle.edge_session_id,
                            "generation": handle.fencing_generation,
                            "seq": handle.inbound_seq + 1,
                            "digit": res.get("digit", ""),
                        }))
                    except Exception:
                        pass
                await websocket.send_text(json.dumps({"ack": res.get("status", "ok"), "event": res.get("event"), "error": res.get("error")}))
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            if handle is not None:
                handle.revoked = True
                handle.disclosure_satisfied = False
                handle.recording_consent_granted = False
                handle.inbound_queue.clear()
                edge._last_outbound_seq_by_session[handle.edge_session_id] = handle.outbound_last_seq
                handle.closed_event.set()
                await handle.egress_gate.revoke_and_drain(
                    close_fn=lambda: asyncio.sleep(0),
                    reason=handle.revoked_reason or "CARRIER_WS_DISCONNECTED",
                )
                edge.repo.mark_edge_socket_closed(
                    handle.tenant_id,
                    carrier,
                    call_sid,
                    edge_session_id=handle.edge_session_id,
                    reason=handle.revoked_reason or "CARRIER_WS_DISCONNECTED",
                )
                async with edge._lock:
                    if edge._sessions_by_id.get(handle.edge_session_id) is handle:
                        edge._sessions_by_id.pop(handle.edge_session_id, None)
                    if edge._sessions_by_key.get((handle.tenant_id, carrier, call_sid)) is handle:
                        edge._sessions_by_key.pop((handle.tenant_id, carrier, call_sid), None)

    @edge_app.websocket("/edge/v1/carrier/twilio/{call_sid}")
    async def edge_twilio_ws(websocket: WebSocket, call_sid: str) -> None:
        await _carrier_ws_endpoint(websocket, "twilio", call_sid)

    @edge_app.websocket("/edge/v1/carrier/exotel/{call_sid}")
    async def edge_exotel_ws(websocket: WebSocket, call_sid: str) -> None:
        await _carrier_ws_endpoint(websocket, "exotel", call_sid)

    @edge_app.websocket("/edge/v1/internal/stream")
    async def edge_internal_worker_ws(websocket: WebSocket) -> None:
        raw_tok, tok_err = extract_header_only_edge_token(websocket)
        if not raw_tok:
            await websocket.close(code=1008, reason=tok_err or "Query string tokens prohibited")
            return
        claims = verify_edge_authorization_token(secret=edge.edge_auth_secret, token=raw_tok)
        if not claims:
            await websocket.close(code=1008, reason="Invalid or expired worker edge authorization")
            return
        hdr_worker = (websocket.headers.get("x-nexus-worker-id") or "").strip()
        if hdr_worker and hdr_worker != claims.worker_id:
            await websocket.close(code=1008, reason="Worker ID binding mismatch")
            return

        ok_sess, sess_err = edge.repo.validate_edge_session(
            claims.tenant_id,
            claims.carrier,
            claims.call_sid,
            edge_session_id=claims.edge_session_id,
            worker_id=claims.worker_id,
            expected_generation=claims.fencing_generation,
        )
        if not ok_sess:
            edge.repo.record_edge_audit_event(
                claims.tenant_id,
                claims.carrier,
                claims.call_sid,
                edge_session_id=claims.edge_session_id,
                fencing_generation=claims.fencing_generation,
                event_type="EDGE_AUTH_REJECTED",
                detail=str(sess_err or "Edge session inactive or superseded"),
            )
            await websocket.close(code=1008, reason=sess_err or "Edge session inactive or superseded")
            return

        res_rec = edge.repo.get_stream_reservation(claims.tenant_id, claims.carrier, claims.call_sid)
        if (
            res_rec is None
            or res_rec.owner_id != claims.worker_id
            or int(res_rec.fencing_generation) != int(claims.fencing_generation)
            or res_rec.takeover_state
            not in (
                TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,
                TakeoverState.ACTIVE_NEW.value,
            )
        ):
            await websocket.close(code=1008, reason="RESERVATION_TAKEOVER_NOT_AUTHORIZED")
            return

        ok_cons, cons_err = edge.repo.consume_edge_authorization(
            claims.tenant_id,
            claims.nonce,
            edge_session_id=claims.edge_session_id,
            carrier=claims.carrier,
            call_sid=claims.call_sid,
            fencing_generation=claims.fencing_generation,
            worker_id=claims.worker_id,
        )
        if not ok_cons:
            await websocket.close(code=1008, reason=cons_err or "One-time worker authorization rejected or replayed")
            return

        handle = edge.get_active_handle(claims.edge_session_id)
        if handle is None or handle.revoked or handle.auth_state not in (
            CarrierAuthState.AUTHENTICATED, CarrierAuthState.MEDIA_ADMITTED
        ):
            await websocket.close(code=1008, reason="CARRIER_SOCKET_NOT_AUTHENTICATED_OR_REVOKED")
            return

        async with edge._lock:
            if handle.internal_ws is not None:
                await websocket.close(code=1008, reason="DUPLICATE_INTERNAL_WORKER_SOCKET")
                return
            handle.internal_ws = websocket
            # Restore monotonic seq floor from a prior handle for this same
            # edge session (replay protection must not reset on reconnect).
            _stored_seq = edge._last_outbound_seq_by_session.get(handle.edge_session_id, 0)
            if _stored_seq > handle.outbound_last_seq:
                handle.outbound_last_seq = _stored_seq
        await websocket.accept()
        edge.repo.record_edge_audit_event(
            claims.tenant_id, claims.carrier, claims.call_sid,
            edge_session_id=claims.edge_session_id, fencing_generation=claims.fencing_generation,
            event_type="INTERNAL_WORKER_CONNECTED", detail=f"worker={claims.worker_id}",
        )

        async with handle.inbound_drain_lock:
            if not handle.is_inbound_capture_permitted():
                handle.inbound_queue.clear()
            while handle.inbound_queue and handle.is_inbound_capture_permitted():
                pcm = handle.inbound_queue.popleft()
                handle.inbound_seq += 1
                await websocket.send_text(json.dumps({
                    "msg_type": "audio",
                    "edge_session_id": handle.edge_session_id,
                    "generation": handle.fencing_generation,
                    "seq": handle.inbound_seq,
                    "sample_rate": edge.sample_rate,
                    "encoding": "pcm16",
                    "payload_b64": base64.b64encode(pcm).decode("ascii"),
                }))

        try:
            while not handle.revoked and handle.egress_gate.is_active:
                raw_txt = await websocket.receive_text()
                if len(raw_txt) > MAX_EDGE_FRAME_BYTES * 2:
                    await websocket.close(code=1009, reason="OVERSIZED_INTERNAL_FRAME")
                    break
                msg = json.loads(raw_txt)
                msg_type = str(msg.get("msg_type") or "")
                if msg_type not in ALLOWED_EDGE_MEDIA_TYPES:
                    await websocket.close(code=1008, reason="INVALID_INTERNAL_MSG_TYPE")
                    break
                if str(msg.get("edge_session_id") or "") != handle.edge_session_id:
                    await websocket.close(code=1008, reason="EDGE_SESSION_MISMATCH")
                    break
                if int(msg.get("generation") or 0) != handle.fencing_generation:
                    await websocket.close(code=1008, reason="STALE_GENERATION_IN_FRAME")
                    break
                # D.6.3 EDGE-CG-04: control frames must fit MAX_EDGE_FRAME_BYTES.
                # Audio frames are bounded by the decoded-PCM check below;
                # their base64 JSON form legitimately exceeds the raw PCM cap,
                # so the transport-level MAX_EDGE_FRAME_BYTES * 2 check above
                # remains the pre-parse bound for them.
                if msg_type != "audio" and len(raw_txt) > MAX_EDGE_FRAME_BYTES:
                    await websocket.close(code=1009, reason="OVERSIZED_INTERNAL_CONTROL_FRAME")
                    break
                # D.6.3 EDGE-CG-01: defense-in-depth frame binding. The
                # authenticated channel already binds tenant/carrier/call/
                # worker/generation via token claims validated at connect;
                # reject any frame whose echoed binding fields disagree.
                if msg.get("tenant_id") is not None and str(msg.get("tenant_id")) != handle.tenant_id:
                    await websocket.close(code=1008, reason="TENANT_MISMATCH_IN_FRAME")
                    break
                if msg.get("carrier") is not None and str(msg.get("carrier")).lower() != handle.carrier:
                    await websocket.close(code=1008, reason="CARRIER_MISMATCH_IN_FRAME")
                    break
                if msg.get("call_sid") is not None and str(msg.get("call_sid")) != handle.call_sid:
                    await websocket.close(code=1008, reason="CALL_MISMATCH_IN_FRAME")
                    break
                if msg_type == "consent_gate":
                    # Consent frames MUST echo full binding (review L-2);
                    # channel auth alone is not sufficient for a grant.
                    if (
                        msg.get("tenant_id") is None or str(msg.get("tenant_id")) != handle.tenant_id
                        or msg.get("carrier") is None or str(msg.get("carrier")).lower() != handle.carrier
                        or msg.get("call_sid") is None or str(msg.get("call_sid")) != handle.call_sid
                    ):
                        await websocket.close(code=1008, reason="CONSENT_BINDING_REQUIRED_OR_MISMATCH")
                        break
                seq = int(msg.get("seq") or 0)
                if seq <= handle.outbound_last_seq:
                    await websocket.close(code=1008, reason="REPLAYED_OR_OUT_OF_ORDER_SEQ")
                    break
                handle.outbound_last_seq = seq

                if msg_type == "ping":
                    await websocket.send_text(json.dumps({"msg_type": "pong", "seq": seq}))
                    continue
                if msg_type == "consent_gate":
                    # Serialize gate application with carrier-side queue drains
                    # (D.6.3 EDGE-CG-03): apply clears the inbound queue on
                    # malformed/not-permitted state and must not interleave
                    # with a drain that is mid-send.
                    async with handle.inbound_drain_lock:
                        applied = handle.apply_consent_gate_message(msg)
                    if not applied:
                        await websocket.close(code=1008, reason="INVALID_CONSENT_GATE_PAYLOAD")
                        break
                    await websocket.send_text(json.dumps({"msg_type": "ack", "seq": seq, "ok": True}))
                    continue
                if msg_type == "clear":
                    await handle.handler.handle_barge_in()
                    continue
                if msg_type == "audio":
                    b64 = str(msg.get("payload_b64") or "")
                    pcm = base64.b64decode(b64, validate=True)
                    if not pcm or len(pcm) > MAX_EDGE_FRAME_BYTES or len(pcm) % 2 != 0:
                        await websocket.close(code=1008, reason="INVALID_PCM16_FRAME")
                        break
                    src_rate = int(msg.get("sample_rate") or edge.sample_rate)
                    sent_ok, err = await edge.send_outbound_carrier_frame(handle, pcm, source_rate=src_rate)
                    if not sent_ok:
                        await websocket.close(code=1008, reason=err or "EDGE_EGRESS_FENCED")
                        break
                    await websocket.send_text(json.dumps({"msg_type": "ack", "seq": seq, "ok": True}))
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception:
            try:
                await websocket.close(code=1008, reason="INTERNAL_PROTOCOL_ERROR")
            except Exception:
                pass
        finally:
            if handle.internal_ws is websocket:
                handle.internal_ws = None
                handle.disclosure_satisfied = False
                handle.recording_consent_granted = False
                handle.inbound_queue.clear()
                edge._last_outbound_seq_by_session[handle.edge_session_id] = handle.outbound_last_seq
                # D.6.3 replay rule: handle.outbound_last_seq is deliberately
                # NOT reset here. Sequence numbers stay monotonic for the
                # lifetime of this handle across internal-socket reconnects;
                # re-authentication opens a new channel but must not reopen
                # replay. A recreated handle (new edge session/generation
                # via takeover) starts at zero only because it is a new
                # authenticated context — sequence continuity for such a
                # recreation would require trusted durable state, which does
                # not currently exist (documented limitation).

    return edge_app


class DistributedTakeoverOrchestrator:
    """
    Executes the explicit 7-state distributed takeover protocol across PostgreSQL, LiveKit SFU,
    Trusted Carrier Media Edge, and Worker Authorization:

      ACTIVE_OLD -> TAKEOVER_PENDING -> SFU_OLD_GENERATION_FENCED -> CARRIER_OLD_SESSION_CLOSED
      -> EDGE_NEW_SESSION_RESERVED -> WORKER_NEW_GENERATION_AUTHORIZED -> ACTIVE_NEW
    """

    def __init__(
        self,
        *,
        repo: Any,
        sfu_coordinator: Any,
        edge_auth_secret: str,
        control_secret: str,
        edge_revoker: Optional[Callable[..., Coroutine[Any, Any, Dict[str, Any]]]] = None,
        isolate_rooms: bool = True,
    ) -> None:
        self.repo = repo
        self.sfu_coordinator = sfu_coordinator
        self.edge_auth_secret = edge_auth_secret
        self.control_secret = control_secret
        self.edge_revoker = edge_revoker
        self.isolate_rooms = isolate_rooms

    async def execute_http_edge_revoke(
        self,
        *,
        edge_base_url: str,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        edge_session_id: Optional[str],
        below_generation: Optional[int],
        timeout_sec: float = 2.0,
    ) -> Dict[str, Any]:
        payload = json.dumps({
            "tenant_id": tenant_id,
            "carrier": carrier,
            "call_sid": call_sid,
            "edge_session_id": edge_session_id,
            "below_generation": below_generation,
            "reason": "GENERATION_SUPERSEDED",
        }).encode("utf-8")
        hdr = _make_control_auth_header(self.control_secret, payload)
        async with httpx.AsyncClient(timeout=timeout_sec) as client:
            resp = await client.post(
                f"{edge_base_url.rstrip('/')}/edge/v1/control/sessions/revoke",
                content=payload,
                headers={"Content-Type": "application/json", "X-Nexus-Control-Auth": hdr},
            )
        if resp.status_code != 200:
            raise CarrierEdgeRevocationError(f"EDGE_REVOCATION_HTTP_{resp.status_code}")
        data = resp.json()
        if not data.get("closed_confirmed"):
            raise CarrierEdgeRevocationError("CARRIER_OLD_SESSION_CLOSE_UNCONFIRMED")
        return data

    async def prepare_new_generation_takeover(
        self,
        *,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        new_owner_id: str,
        edge_node_id: str,
        account_sid: str = "",
        expected_stream_sid: Optional[str] = None,
        edge_base_url: Optional[str] = None,
        local_edge: Optional[CarrierMediaEdge] = None,
        ttl_sec: float = 60.0,
    ) -> Dict[str, Any]:
        t_start = time.perf_counter()

        ok_acq, res, acq_err = self.repo.acquire_stream_reservation(
            tenant_id,
            carrier,
            call_sid,
            owner_id=new_owner_id,
            ttl_sec=ttl_sec,
            require_takeover_eviction=None,
            isolate_rooms=self.isolate_rooms,
        )
        if not ok_acq or res is None:
            raise LiveKitEvictionError(acq_err or "STREAM_RESERVATION_CONFLICT")

        gen = int(res.fencing_generation)
        new_room = str(res.livekit_room or "")
        is_takeover = res.takeover_state != TakeoverState.ACTIVE_NEW.value or res.prev_fencing_generation is not None

        if is_takeover:
            ev_res = await self.sfu_coordinator.execute_takeover_eviction(
                tenant_id=tenant_id,
                carrier=carrier,
                call_sid=call_sid,
                owner_id=new_owner_id,
                expected_generation=gen,
                livekit_room=new_room,
                activate=False,
            )
            if not ev_res.confirmed:
                raise LiveKitEvictionError("SFU_OLD_GENERATION_FENCING_UNCONFIRMED")
            prev_edge = self.repo.get_edge_session(tenant_id, carrier, call_sid)
            if prev_edge is not None and int(prev_edge.fencing_generation) < gen:
                if self.edge_revoker is not None:
                    rev_out = await self.edge_revoker(
                        tenant_id=tenant_id,
                        carrier=carrier,
                        call_sid=call_sid,
                        edge_session_id=prev_edge.edge_session_id,
                        below_generation=gen,
                    )
                    if not rev_out.get("closed_confirmed"):
                        raise CarrierEdgeRevocationError("CARRIER_EDGE_CLOSE_UNCONFIRMED")
                elif local_edge is not None:
                    rev_out = await local_edge.revoke_and_close_session(
                        tenant_id=tenant_id,
                        carrier=carrier,
                        call_sid=call_sid,
                        edge_session_id=prev_edge.edge_session_id,
                        below_generation=gen,
                    )
                    if not rev_out.get("closed_confirmed"):
                        raise CarrierEdgeRevocationError("CARRIER_EDGE_CLOSE_UNCONFIRMED")
                elif edge_base_url:
                    await self.execute_http_edge_revoke(
                        edge_base_url=edge_base_url,
                        tenant_id=tenant_id,
                        carrier=carrier,
                        call_sid=call_sid,
                        edge_session_id=prev_edge.edge_session_id,
                        below_generation=gen,
                    )
                else:
                    if prev_edge.socket_open:
                        raise CarrierEdgeRevocationError("CARRIER_EDGE_UNREACHABLE_SOCKET_UNCERTAIN")

            ok_c, _, err_c = self.repo.advance_stream_takeover_state(
                tenant_id, carrier, call_sid, new_owner_id,
                expected_generation=gen,
                target_state=TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,
                allowed_from_states=(TakeoverState.SFU_OLD_GENERATION_FENCED.value,),
            )
            if not ok_c:
                raise CarrierEdgeRevocationError(err_c or "FAILED_ADVANCING_TO_CARRIER_CLOSED")
        else:
            self.repo.advance_stream_takeover_state(
                tenant_id, carrier, call_sid, new_owner_id,
                expected_generation=gen,
                target_state=TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,
                allowed_from_states=(TakeoverState.ACTIVE_NEW.value,),
            )

        new_edge_sid = f"edge-{uuid.uuid4().hex[:16]}"
        ok_edge, edge_rec, edge_err = self.repo.acquire_edge_session(
            tenant_id,
            carrier,
            call_sid,
            edge_session_id=new_edge_sid,
            edge_node_id=edge_node_id,
            owner_worker_id=new_owner_id,
            fencing_generation=gen,
            ttl_sec=ttl_sec,
        )
        if not ok_edge or edge_rec is None:
            raise CarrierEdgeRevocationError(edge_err or "EDGE_NEW_SESSION_RESERVE_FAILED")

        if hasattr(self.sfu_coordinator.room_admin, "create_room"):
            await self.sfu_coordinator.room_admin.create_room(new_room, timeout_sec=self.sfu_coordinator.rpc_timeout_sec)

        ok_e_st, _, err_e_st = self.repo.advance_stream_takeover_state(
            tenant_id, carrier, call_sid, new_owner_id,
            expected_generation=gen,
            target_state=TakeoverState.EDGE_NEW_SESSION_RESERVED.value,
            allowed_from_states=(TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,),
        )
        if not ok_e_st:
            raise CarrierEdgeRevocationError(err_e_st or "FAILED_ADVANCING_TO_EDGE_RESERVED")

        carrier_cap, carrier_claims = record_and_mint_carrier_capability(
            self.repo,
            secret=self.edge_auth_secret,
            tenant_id=tenant_id,
            carrier=carrier,
            call_sid=call_sid,
            account_sid=account_sid,
            fencing_generation=gen,
            edge_session_id=new_edge_sid,
            worker_id=new_owner_id,
            expected_stream_sid=expected_stream_sid,
            ttl_sec=30.0,
        )
        worker_tok, worker_claims = record_and_mint_edge_authorization(
            self.repo,
            secret=self.edge_auth_secret,
            tenant_id=tenant_id,
            carrier=carrier,
            call_sid=call_sid,
            fencing_generation=gen,
            edge_session_id=new_edge_sid,
            worker_id=new_owner_id,
            ttl_sec=30.0,
        )
        ok_w_st, _, err_w_st = self.repo.advance_stream_takeover_state(
            tenant_id, carrier, call_sid, new_owner_id,
            expected_generation=gen,
            target_state=TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,
            allowed_from_states=(TakeoverState.EDGE_NEW_SESSION_RESERVED.value,),
        )
        if not ok_w_st:
            raise EdgeAuthorizationError(err_w_st or "FAILED_ADVANCING_TO_WORKER_AUTHORIZED")

        return {
            "reservation": res,
            "edge_session": edge_rec,
            "generation": gen,
            "livekit_room": new_room,
            "participant_identity": res.participant_identity,
            "edge_session_id": new_edge_sid,
            "carrier_capability": carrier_cap,
            "carrier_edge_token": carrier_cap,
            "worker_edge_token": worker_tok,
            "carrier_nonce": carrier_claims.nonce,
            "worker_nonce": worker_claims.nonce,
            "prepare_latency_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
        }

    def activate_session(
        self,
        *,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        fencing_generation: int,
    ) -> Any:
        ok, res, err = self.repo.advance_stream_takeover_state(
            tenant_id,
            carrier,
            call_sid,
            owner_id,
            expected_generation=int(fencing_generation),
            target_state=TakeoverState.ACTIVE_NEW.value,
            allowed_from_states=(TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,),
        )
        if not ok or res is None:
            raise EdgeAuthorizationError(err or "ACTIVATE_SESSION_REJECTED")
        return res

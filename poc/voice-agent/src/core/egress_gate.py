"""
Shared Asynchronous Egress & Publication Fencing Gate (Phase 3B.2.5 / 3B.2.6).

Used identically by:
- CarrierMediaSessionRunner.egress_gate (Twilio / Exotel / WebSocket control egress)
- LiveKitVoiceAgent.publication_gate (LiveKit WebRTC audio capture, track publish, and data packets)

Provides:
- Explicit OPEN -> CLOSING -> CLOSED lifecycle (never reopens on drain/cleanup timeout).
- Atomic admission & in-flight operation registration relative to shutdown/lease-loss fence.
- Optional monotonic distributed fencing-generation validation.
- Bounded cancellation and drain of registered in-flight tasks.
- Sanitized low-cardinality metrics (`carrier`, `reason`, `stage` only).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum
import inspect
import threading
import time
import uuid
from typing import Any, Callable, Dict, Optional

from src.core.config_schema import ConfigurationError, is_strict_environment
from src.core.observability import GLOBAL_METRICS


class EgressGateState(str, Enum):
    OPEN = "OPEN"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


@dataclass(frozen=True)
class EgressSendResult:
    admitted: bool
    dispatched: bool
    completed: bool
    rejected_before_dispatch: bool
    completed_after_fence: bool
    cancelled: bool = False
    timed_out: bool = False
    failed: bool = False
    reason: Optional[str] = None
    fencing_generation: Optional[int] = None

    def __bool__(self) -> bool:
        return self.completed


class MediaEgressGate:
    """
    Serialized, cancellation-aware asynchronous gate for carrier egress and LiveKit publication.
    """

    def __init__(
        self,
        *,
        carrier: str,
        raw_sender: Optional[Callable[[str], Any]] = None,
        session_active_check: Callable[[], bool] = lambda: True,
        send_timeout_sec: Optional[float] = 2.0,
        drain_timeout_sec: float = 1.0,
        fencing_generation: Optional[int] = None,
        generation_validator: Optional[Callable[[int], bool]] = None,
        strict_mode: Optional[bool] = None,
        require_generation_validator: bool = False,
    ):
        env_strict = is_strict_environment()
        if strict_mode is False and env_strict:
            raise ConfigurationError(
                "Cannot downgrade strict_mode=False on MediaEgressGate in staging/production."
            )
        self.strict_mode = env_strict or bool(strict_mode)
        if fencing_generation is not None and (self.strict_mode or require_generation_validator):
            if generation_validator is None or not callable(generation_validator):
                raise ConfigurationError(
                    "Non-permissive callable generation_validator is required when fencing_generation is configured."
                )

        self.carrier = carrier
        self._raw_sender = raw_sender
        self._session_active_check = session_active_check
        self.send_timeout_sec = send_timeout_sec
        self.drain_timeout_sec = float(drain_timeout_sec)
        self.fencing_generation = fencing_generation
        self._generation_validator = generation_validator

        self._sync_lock = threading.RLock()
        self._admission_lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()

        self._state: EgressGateState = EgressGateState.OPEN
        self._in_flight: Dict[str, asyncio.Task[EgressSendResult]] = {}
        self._in_flight_meta: Dict[str, Dict[str, Any]] = {}

        self.close_reason: Optional[str] = None
        self.rejected_before_dispatch_count: int = 0
        self.admitted_count: int = 0
        self.dispatched_before_fence_count: int = 0
        self.handed_to_transport_count: int = 0
        self.completed_total_count: int = 0
        self.completed_after_fence_count: int = 0
        self.cancelled_count: int = 0
        self.timed_out_count: int = 0
        self.failed_count: int = 0
        self.in_flight_at_shutdown_count: int = 0
        self.drain_duration_sec: float = 0.0
        self.cleanup_timed_out: bool = False

    def _generation_valid_locked(self) -> bool:
        if self.fencing_generation is not None and self._generation_validator is not None:
            try:
                return bool(self._generation_validator(self.fencing_generation))
            except Exception:
                return False
        return True

    def _is_gate_eligible_locked(self) -> bool:
        return (
            self._state == EgressGateState.OPEN
            and self._session_active_check()
            and self._generation_valid_locked()
        )

    @property
    def state(self) -> EgressGateState:
        with self._sync_lock:
            return self._state

    @property
    def is_open(self) -> bool:
        with self._sync_lock:
            return self._is_gate_eligible_locked()

    @property
    def in_flight_count(self) -> int:
        with self._sync_lock:
            return len(self._in_flight)

    def _reject(self, stage: str, *, admitted: bool = False, reason: Optional[str] = None) -> EgressSendResult:
        with self._sync_lock:
            self.rejected_before_dispatch_count += 1
            if self.fencing_generation is not None and not self._generation_valid_locked():
                eff_reason = reason or "STALE_FENCING_GENERATION"
            else:
                eff_reason = reason or self.close_reason or "EGRESS_GATE_CLOSED"
            gen = self.fencing_generation
        GLOBAL_METRICS.egress_sends_rejected_total.inc(carrier=self.carrier, stage=stage)
        return EgressSendResult(
            admitted=admitted,
            dispatched=False,
            completed=False,
            rejected_before_dispatch=True,
            completed_after_fence=False,
            reason=eff_reason,
            fencing_generation=gen,
        )

    def begin_fence(self, reason: str = "SESSION_CLOSED") -> None:
        """Atomically transitions gate from OPEN -> CLOSING before cleanup awaits begin."""
        should_record_metric = False
        in_flight_snapshot = 0
        with self._sync_lock:
            if self._state == EgressGateState.OPEN:
                self._state = EgressGateState.CLOSING
                self.close_reason = reason
                in_flight_snapshot = len(self._in_flight)
                self.in_flight_at_shutdown_count = in_flight_snapshot
                should_record_metric = True
            elif reason == "RESERVATION_LEASE_LOST" and self.close_reason != "RESERVATION_LEASE_LOST":
                self.close_reason = "RESERVATION_LEASE_LOST"
        if should_record_metric:
            GLOBAL_METRICS.egress_gate_closures_total.inc(carrier=self.carrier, reason=reason)
            GLOBAL_METRICS.egress_in_flight_at_shutdown.observe(
                float(in_flight_snapshot), carrier=self.carrier, reason=reason
            )

    async def send(self, payload: str, *, operation: str = "media") -> EgressSendResult:
        """Admits, serializes, dispatches, and tracks a single string payload send."""
        if self._raw_sender is None:
            raise RuntimeError("MediaEgressGate.send() requires raw_sender to be configured.")
        sender = self._raw_sender
        return await self.execute(operation, lambda: sender(payload))

    async def execute(self, operation: str, fn: Callable[[], Any]) -> EgressSendResult:
        """Admits, serializes, executes, and tracks an arbitrary async/sync egress/publication operation."""
        with self._sync_lock:
            if not self._is_gate_eligible_locked():
                return self._reject("pre_admission")

        op_task: Optional[asyncio.Task[EgressSendResult]] = None
        async with self._admission_lock:
            with self._sync_lock:
                if not self._is_gate_eligible_locked():
                    return self._reject("waiting_admission")
                op_id = uuid.uuid4().hex
                self.admitted_count += 1
                self._in_flight_meta[op_id] = {
                    "handed": False,
                    "operation": operation,
                    "timed_out": False,
                    "gate_cancelled": False,
                }
                op_task = asyncio.create_task(
                    self._execute_admitted_op(op_id, fn),
                    name=f"egress-{self.carrier}-{operation}-{op_id[:8]}",
                )
                self._in_flight[op_id] = op_task

        try:
            return await op_task
        except asyncio.CancelledError:
            if not op_task.done():
                op_task.cancel()
            raise

    async def _execute_admitted_op(self, op_id: str, fn: Callable[[], Any]) -> EgressSendResult:
        try:
            async with self._dispatch_lock:
                with self._sync_lock:
                    if not self._is_gate_eligible_locked():
                        return self._reject("pre_dispatch", admitted=True)
                    self.dispatched_before_fence_count += 1
                    self.handed_to_transport_count += 1
                    if op_id in self._in_flight_meta:
                        self._in_flight_meta[op_id]["handed"] = True
                    gen = self.fencing_generation

                raw_res = fn()
                if inspect.isawaitable(raw_res):
                    if self.send_timeout_sec is not None:
                        await asyncio.wait_for(raw_res, timeout=self.send_timeout_sec)
                    else:
                        await raw_res

                with self._sync_lock:
                    fence_active = self._state != EgressGateState.OPEN
                    self.completed_total_count += 1
                    if fence_active:
                        self.completed_after_fence_count += 1
                return EgressSendResult(
                    admitted=True,
                    dispatched=True,
                    completed=True,
                    rejected_before_dispatch=False,
                    completed_after_fence=fence_active,
                    fencing_generation=gen,
                )
        except (asyncio.TimeoutError, TimeoutError):
            with self._sync_lock:
                self.timed_out_count += 1
                gen = self.fencing_generation
            GLOBAL_METRICS.egress_send_timeouts_total.inc(carrier=self.carrier)
            return EgressSendResult(
                admitted=True,
                dispatched=True,
                completed=False,
                rejected_before_dispatch=False,
                completed_after_fence=False,
                timed_out=True,
                reason="SEND_TIMEOUT",
                fencing_generation=gen,
            )
        except asyncio.CancelledError:
            with self._sync_lock:
                self.cancelled_count += 1
                eff_reason = self.close_reason or "SEND_CANCELLED"
                meta = self._in_flight_meta.get(op_id, {})
                gate_cancelled = bool(meta.get("gate_cancelled", False))
                handed = bool(meta.get("handed", False))
                gen = self.fencing_generation
            GLOBAL_METRICS.egress_send_cancellations_total.inc(carrier=self.carrier)
            if not gate_cancelled:
                raise
            return EgressSendResult(
                admitted=True,
                dispatched=handed,
                completed=False,
                rejected_before_dispatch=False,
                completed_after_fence=False,
                cancelled=True,
                reason=eff_reason,
                fencing_generation=gen,
            )
        except Exception as exc:
            with self._sync_lock:
                self.failed_count += 1
                handed = bool(self._in_flight_meta.get(op_id, {}).get("handed", False))
                gen = self.fencing_generation
            return EgressSendResult(
                admitted=True,
                dispatched=handed,
                completed=False,
                rejected_before_dispatch=False,
                completed_after_fence=False,
                failed=True,
                reason=f"SEND_ERROR:{type(exc).__name__}",
                fencing_generation=gen,
            )
        finally:
            with self._sync_lock:
                self._in_flight.pop(op_id, None)
                self._in_flight_meta.pop(op_id, None)

    async def close_and_drain(self, *, reason: str = "SESSION_CLOSED", timeout_sec: Optional[float] = None) -> float:
        """Closes gate atomically and cancels/drains in-flight operations within bounded timeout."""
        self.begin_fence(reason=reason)
        effective_timeout = timeout_sec if timeout_sec is not None else self.drain_timeout_sec
        async with self._close_lock:
            with self._sync_lock:
                if self._state == EgressGateState.CLOSED:
                    return self.drain_duration_sec
                tasks = list(self._in_flight.values())
                for meta in self._in_flight_meta.values():
                    meta["gate_cancelled"] = True
            t0 = time.monotonic()
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                _done, pending = await asyncio.wait(tasks, timeout=effective_timeout)
                if pending:
                    with self._sync_lock:
                        self.cleanup_timed_out = True
                        self.timed_out_count += len(pending)
                    GLOBAL_METRICS.egress_cleanup_timeouts_total.inc(carrier=self.carrier)
            duration = round(time.monotonic() - t0, 6)
            with self._sync_lock:
                self.drain_duration_sec = duration
                self._state = EgressGateState.CLOSED
                eff_reason = self.close_reason or reason
            GLOBAL_METRICS.egress_drain_duration_seconds.observe(duration, carrier=self.carrier, reason=eff_reason)
            return duration

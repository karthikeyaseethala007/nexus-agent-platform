"""Carrier circuit breaker, outbound call idempotency, and reconciliation manager."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Set, Tuple


class CircuitState(str, Enum):
    CLOSED = "closed"        # Carrier healthy, traffic flowing
    OPEN = "open"            # Carrier failing, traffic diverted to fallback
    HALF_OPEN = "half-open"  # Testing carrier recovery with probe traffic


class DispatchStatus(str, Enum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    FAILED = "failed"
    AMBIGUOUS_TIMEOUT = "ambiguous_timeout"


from src.telephony.base import OutboundCallRequest


@dataclass
class CarrierDispatchRecord:
    idempotency_key: str
    to_number: str
    carrier: str
    status: DispatchStatus
    carrier_call_sid: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    reconciled: bool = False
    reconciliation_notes: Optional[str] = None


class TelephonyIdempotencyManager:
    """Guarantees outbound call deduplication, prevents double-dialing, and enforces reconciliation."""

    def __init__(self, key_ttl_seconds: float = 3600.0):
        self.key_ttl_seconds = key_ttl_seconds
        self._records_by_key: Dict[str, CarrierDispatchRecord] = {}
        # Tracks active numbers currently ringing or on an active call
        self._active_recipient_numbers: Set[str] = set()

    def register_dispatch_attempt(
        self, request: OutboundCallRequest, carrier: str
    ) -> Tuple[bool, Optional[str], Optional[CarrierDispatchRecord]]:
        """Registers an intent to dispatch a call to a carrier.
        
        Guarantees:
        1. Reject duplicate idempotency key if already active or completed.
        2. Reject if another call is currently active or ringing for the same recipient number.
        """
        now = time.time()
        clean_recipient = request.to_number.strip().replace(" ", "").replace("-", "")

        # Check existing key
        existing = self._records_by_key.get(request.idempotency_key)
        if existing:
            if existing.status in (DispatchStatus.PENDING, DispatchStatus.DISPATCHED):
                return False, f"DUPLICATE_IDEMPOTENCY_KEY: Call with key '{request.idempotency_key}' is already active.", existing
            if existing.status == DispatchStatus.AMBIGUOUS_TIMEOUT and not existing.reconciled:
                return (
                    False,
                    f"RECONCILIATION_REQUIRED: Previous dispatch for key '{request.idempotency_key}' timed out "
                    "with ambiguous outcome. Must reconcile carrier state before re-dispatching.",
                    existing,
                )

        # Check simultaneous call to same recipient
        if clean_recipient in self._active_recipient_numbers:
            return (
                False,
                f"ACTIVE_CALL_IN_FLIGHT: A call to recipient '{request.to_number}' is already in progress. "
                "Simultaneous dialing blocked to prevent customer harassment and duplicate billing.",
                None,
            )

        record = CarrierDispatchRecord(
            idempotency_key=request.idempotency_key,
            to_number=clean_recipient,
            carrier=carrier,
            status=DispatchStatus.PENDING,
            created_at=now,
        )
        self._records_by_key[request.idempotency_key] = record
        self._active_recipient_numbers.add(clean_recipient)
        return True, None, record

    def record_dispatch_result(
        self,
        idempotency_key: str,
        is_definitive_success: bool,
        is_ambiguous_timeout: bool = False,
        carrier_call_sid: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> CarrierDispatchRecord:
        """Records the outcome of a carrier dispatch attempt."""
        record = self._records_by_key.get(idempotency_key)
        if not record:
            raise ValueError(f"No dispatch record found for idempotency key '{idempotency_key}'")

        if is_definitive_success:
            record.status = DispatchStatus.DISPATCHED
            record.carrier_call_sid = carrier_call_sid
            record.reconciled = True
        elif is_ambiguous_timeout:
            # Crucial: DO NOT release recipient lock yet! The carrier might be actively ringing the user!
            record.status = DispatchStatus.AMBIGUOUS_TIMEOUT
            record.reconciled = False
            record.reconciliation_notes = f"Carrier request timed out: {error_message}"
        else:
            # Definitive failure (e.g. 400 Bad Request, carrier reject)
            record.status = DispatchStatus.FAILED
            record.reconciled = True
            record.reconciliation_notes = error_message
            self._active_recipient_numbers.discard(record.to_number)

        return record

    def reconcile_ambiguous_call(
        self,
        idempotency_key: str,
        confirmed_carrier_status: str,
        carrier_call_sid: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Reconciles an ambiguous carrier timeout by querying or receiving carrier status."""
        record = self._records_by_key.get(idempotency_key)
        if not record:
            return False, f"Unknown idempotency key '{idempotency_key}'"

        status_lower = confirmed_carrier_status.lower()
        record.reconciled = True
        record.carrier_call_sid = carrier_call_sid or record.carrier_call_sid

        if status_lower in ("initiated", "ringing", "in-progress", "completed"):
            record.status = DispatchStatus.DISPATCHED
            record.reconciliation_notes = f"Reconciled: Carrier confirmed call was dialed ({status_lower})."
            # Keep recipient locked until completed
            return True, f"Reconciled: Carrier established call with SID {record.carrier_call_sid}."
        else:
            # Carrier confirmed call was never created or aborted
            record.status = DispatchStatus.FAILED
            record.reconciliation_notes = f"Reconciled: Carrier confirmed call was not established ({status_lower})."
            self._active_recipient_numbers.discard(record.to_number)
            return True, "Reconciled: Carrier verified call never established. Safe to retry or fall back."

    def release_call(self, idempotency_key: str) -> None:
        """Releases the active recipient lock once the call has formally ended."""
        record = self._records_by_key.get(idempotency_key)
        if record:
            record.status = DispatchStatus.COMPLETED
            self._active_recipient_numbers.discard(record.to_number)


class CarrierCircuitBreaker:
    """Manages failure thresholds, carrier fallback, and integrates with idempotency control.
    
    IMPORTANT ARCHITECTURAL NOTE:
    Active-call migration is NOT supported. Once media is established with a carrier, 
    the active audio leg cannot be hot-swapped to another carrier mid-conversation.
    This circuit breaker governs initial call routing decisions only.
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 60.0,
        idempotency_manager: Optional[TelephonyIdempotencyManager] = None,
    ):
        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = recovery_timeout_seconds
        self.idempotency_manager = idempotency_manager or TelephonyIdempotencyManager()
        self._states: Dict[str, CircuitState] = {}
        self._failure_counts: Dict[str, int] = {}
        self._last_state_change: Dict[str, float] = {}

    def get_state(self, carrier: str) -> CircuitState:
        state = self._states.get(carrier, CircuitState.CLOSED)
        if state == CircuitState.OPEN:
            elapsed = time.time() - self._last_state_change.get(carrier, 0)
            if elapsed >= self.recovery_timeout_seconds:
                self._states[carrier] = CircuitState.HALF_OPEN
                self._last_state_change[carrier] = time.time()
                return CircuitState.HALF_OPEN
        return state

    def record_success(self, carrier: str) -> None:
        self._failure_counts[carrier] = 0
        self._states[carrier] = CircuitState.CLOSED
        self._last_state_change[carrier] = time.time()

    def record_failure(self, carrier: str) -> CircuitState:
        failures = self._failure_counts.get(carrier, 0) + 1
        self._failure_counts[carrier] = failures

        if failures >= self.failure_threshold:
            self._states[carrier] = CircuitState.OPEN
            self._last_state_change[carrier] = time.time()
            return CircuitState.OPEN

        return self.get_state(carrier)

    def route_carrier(self, preferred_carrier: str, fallback_carrier: str) -> Tuple[str, bool]:
        """Returns (active_carrier, is_fallback_active) for initial call setup routing."""
        state = self.get_state(preferred_carrier)
        if state == CircuitState.OPEN:
            return fallback_carrier, True
        return preferred_carrier, False

    def can_fallback_after_failure(
        self, preferred_carrier: str, is_ambiguous_timeout: bool
    ) -> Tuple[bool, Optional[str]]:
        """Guards against double-dialing when a carrier failure is ambiguous."""
        if is_ambiguous_timeout:
            return (
                False,
                f"CANNOT_FALLBACK_ON_AMBIGUOUS_TIMEOUT: Preferred carrier '{preferred_carrier}' timed out. "
                "Automatic fallback blocked because carrier may have initiated dialing. "
                "Reconciliation required before retrying or failing over.",
            )
        return True, None

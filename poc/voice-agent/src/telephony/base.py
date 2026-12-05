"""Base telephony adapter abstractions, data classes, error categories, and tenant registry."""

from __future__ import annotations

import abc
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional, Tuple


class CallDirection(str, Enum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class CallStatus(str, Enum):
    QUEUED = "queued"
    RINGING = "ringing"
    IN_PROGRESS = "in-progress"
    COMPLETED = "completed"
    BUSY = "busy"
    NO_ANSWER = "no-answer"
    FAILED = "failed"
    CANCELED = "canceled"
    AMBIGUOUS_TIMEOUT = "ambiguous_timeout"


class TelephonyErrorCategory(str, Enum):
    """Normalized telephony error classification governing retry and circuit-breaker behavior."""
    FATAL_CLIENT_ERROR = "fatal_client_error"        # 400 Bad Request, 401 Unauthorized, invalid E.164, unallocated number (no retry)
    RETRYABLE_SERVER_ERROR = "retryable_server_error"  # 429 Rate Limit, 500 Internal, 503 Service Unavailable (safe backoff retry)
    AMBIGUOUS_TIMEOUT = "ambiguous_timeout"            # 504 Gateway Timeout, connection drop (STRICTLY NO REDIAL without carrier status query)
    POLICY_VIOLATION = "policy_violation"              # DND/NDNC blocked, DLT unapproved, IRSF blocked, calling hours violation (no retry)


@dataclass
class TwilioCredentials:
    account_sid: str
    auth_token: str
    from_phone_number: str
    twiml_app_sid: Optional[str] = None
    status_callback_url: Optional[str] = None

    def mask(self) -> Dict[str, str]:
        """Returns safe sanitized representation for logging."""
        return {
            "account_sid": self.account_sid[:4] + "..." + self.account_sid[-4:] if len(self.account_sid) >= 8 else "***",
            "auth_token": "***REDACTED***",
            "from_phone_number": self.from_phone_number[:3] + "..." + self.from_phone_number[-4:] if len(self.from_phone_number) >= 7 else "***",
        }


@dataclass
class ExotelCredentials:
    account_sid: str
    api_key: str
    api_token: str
    caller_id: str  # ExoPhone
    app_id: Optional[str] = None
    passthru_url: Optional[str] = None
    status_callback_url: Optional[str] = None

    def mask(self) -> Dict[str, str]:
        """Returns safe sanitized representation for logging."""
        return {
            "account_sid": self.account_sid[:4] + "..." + self.account_sid[-4:] if len(self.account_sid) >= 8 else "***",
            "api_key": self.api_key[:4] + "..." if len(self.api_key) >= 4 else "***",
            "api_token": "***REDACTED***",
            "caller_id": self.caller_id[:3] + "..." + self.caller_id[-4:] if len(self.caller_id) >= 7 else "***",
        }


@dataclass
class CallSessionInfo:
    call_sid: str
    carrier: str  # "twilio" or "exotel"
    from_number: str
    to_number: str
    direction: CallDirection
    status: CallStatus
    tenant_id: str
    agent_id: str
    started_at: float = field(default_factory=time.time)
    ended_at: Optional[float] = None
    recording_url: Optional[str] = None
    media_stream_id: Optional[str] = None
    sip_target_uri: Optional[str] = None
    custom_metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CallLifecycleEvent:
    event_id: str
    call_sid: str
    carrier: str
    tenant_id: str
    status: CallStatus
    timestamp: float = field(default_factory=time.time)
    error_category: Optional[TelephonyErrorCategory] = None
    error_message: Optional[str] = None
    raw_carrier_metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OutboundCallRequest:
    idempotency_key: str
    tenant_id: str
    agent_id: str
    from_number: str
    to_number: str
    dlt_template_id: Optional[str] = None  # Required for Indian TRAI/DLT traffic
    media_stream_url: Optional[str] = None
    sip_target_uri: Optional[str] = None
    custom_parameters: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)


@dataclass
class OutboundCallResult:
    success: bool
    call_sid: Optional[str] = None
    status: CallStatus = CallStatus.QUEUED
    error_category: Optional[TelephonyErrorCategory] = None
    error_message: Optional[str] = None
    is_ambiguous_timeout: bool = False
    carrier_request_payload: Optional[Dict[str, Any]] = None
    raw_response: Optional[Dict[str, Any]] = None


@dataclass
class ReconciliationResult:
    reconciled: bool
    idempotency_key: str
    call_sid: Optional[str]
    final_status: CallStatus
    action_taken: str
    notes: str


class TenantCarrierRegistry:
    """Thread-safe registry maintaining tenant-isolated carrier credentials without cross-tenant leakage."""

    def __init__(self):
        self._lock = threading.Lock()
        self._twilio_credentials: Dict[str, TwilioCredentials] = {}
        self._exotel_credentials: Dict[str, ExotelCredentials] = {}

    def register_twilio(self, tenant_id: str, credentials: TwilioCredentials) -> None:
        with self._lock:
            self._twilio_credentials[tenant_id] = credentials

    def register_exotel(self, tenant_id: str, credentials: ExotelCredentials) -> None:
        with self._lock:
            self._exotel_credentials[tenant_id] = credentials

    def get_twilio(self, tenant_id: str) -> Optional[TwilioCredentials]:
        with self._lock:
            return self._twilio_credentials.get(tenant_id)

    def get_exotel(self, tenant_id: str) -> Optional[ExotelCredentials]:
        with self._lock:
            return self._exotel_credentials.get(tenant_id)

    def has_credentials(self, tenant_id: str, carrier: str) -> bool:
        with self._lock:
            if carrier == "twilio":
                return tenant_id in self._twilio_credentials
            elif carrier == "exotel":
                return tenant_id in self._exotel_credentials
            return False


class BaseTelephonyAdapter(abc.ABC):
    """Abstract interface isolating carrier-specific signaling, media streaming and callbacks."""

    @property
    @abc.abstractmethod
    def carrier_name(self) -> str:
        pass

    @abc.abstractmethod
    def validate_incoming_webhook(
        self, url: str, headers: Dict[str, str], post_data: Dict[str, Any], timestamp: Optional[float] = None
    ) -> bool:
        """Validates incoming webhook cryptographic signatures or bearer tokens."""
        pass

    @abc.abstractmethod
    def parse_inbound_call(self, payload: Dict[str, Any], tenant_id: str, agent_id: str) -> CallSessionInfo:
        """Extracts standardized CallSessionInfo from raw carrier webhook payload."""
        pass

    @abc.abstractmethod
    def generate_inbound_response(self, session: CallSessionInfo, stream_url: str) -> Tuple[str, str]:
        """Returns carrier-specific response markup (e.g. TwiML XML or Exotel JSON) and content type."""
        pass

    @abc.abstractmethod
    def parse_status_callback(self, payload: Dict[str, Any]) -> Tuple[str, CallStatus]:
        """Parses carrier call status update, returning (call_sid, CallStatus)."""
        pass

    @abc.abstractmethod
    def construct_outbound_call_request(
        self, request: OutboundCallRequest, credentials: Any
    ) -> Dict[str, Any]:
        """Constructs an unexecuted HTTP POST payload and headers for carrier call dispatch."""
        pass

    @abc.abstractmethod
    def simulate_outbound_call(
        self,
        request: OutboundCallRequest,
        credentials: Any,
        mock_response: Optional[Dict[str, Any]] = None,
        mock_error: Optional[Exception] = None,
        idempotency_manager: Optional[Any] = None,
        reference_dt: Optional[datetime] = None,
    ) -> OutboundCallResult:
        """Simulates carrier outbound call API interaction without making real network calls."""
        pass

    @abc.abstractmethod
    def classify_carrier_error(
        self, status_code: int, error_code: Optional[str] = None, response_body: str = ""
    ) -> Tuple[TelephonyErrorCategory, bool]:
        """Classifies HTTP/carrier errors into standard category and returns (category, is_retryable)."""
        pass

    @abc.abstractmethod
    def reconcile_call_status(
        self,
        idempotency_key: str,
        call_sid: Optional[str],
        credentials: Any,
        mock_carrier_query: Optional[Dict[str, Any]] = None,
        idempotency_manager: Optional[Any] = None,
    ) -> ReconciliationResult:
        """Reconciles ambiguous timeout state by verifying carrier ledger before releasing recipient locks."""
        pass

    @abc.abstractmethod
    def normalize_lifecycle_event(
        self, raw_payload: Dict[str, Any], tenant_id: str
    ) -> CallLifecycleEvent:
        """Converts raw webhook payload into sanitized, standardized CallLifecycleEvent."""
        pass

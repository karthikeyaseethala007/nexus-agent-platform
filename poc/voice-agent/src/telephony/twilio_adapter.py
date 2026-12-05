"""Twilio telephony adapter implementing Media Streams (WebSocket), outbound dispatch, and reconciliation."""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape as _xml_escape

from src.core.security import DestinationPolicy, VoiceSecurityValidator
from src.telephony.base import (
    BaseTelephonyAdapter,
    CallDirection,
    CallLifecycleEvent,
    CallSessionInfo,
    CallStatus,
    OutboundCallRequest,
    OutboundCallResult,
    ReconciliationResult,
    TelephonyErrorCategory,
    TwilioCredentials,
)
from src.telephony.circuit_breaker import DispatchStatus, TelephonyIdempotencyManager
from src.telephony.codecs import AudioResampler, MuLawCodec


class TwilioAdapter(BaseTelephonyAdapter):
    """Twilio carrier adapter with webhook HMAC-SHA1 validation, outbound dispatch, and Media Streams."""

    def __init__(
        self,
        auth_token: str = "",
        account_sid: str = "",
        destination_policy: Optional[DestinationPolicy] = None,
        http_client: Optional[Any] = None,
        emulator_mode: bool = False,
        telephony_repo: Optional[Any] = None,
    ):
        self._auth_token = auth_token
        self._account_sid = account_sid
        self.destination_policy = destination_policy or DestinationPolicy()
        from src.telephony.compliance import TelecomComplianceEvaluator
        self.compliance_evaluator = TelecomComplianceEvaluator(self.destination_policy)
        self._http_client = http_client
        self.emulator_mode = emulator_mode
        self.telephony_repo = telephony_repo

    @property
    def carrier_name(self) -> str:
        return "twilio"

    def validate_incoming_webhook(
        self,
        url: str,
        headers: Dict[str, str],
        post_data: Dict[str, Any],
        timestamp: Optional[float] = None,
        tenant_id: Optional[str] = None,
        client_ip: Optional[str] = None,
        trusted_proxies: Optional[List[str]] = None,
    ) -> bool:
        """Validates X-Twilio-Signature against HMAC-SHA1 with proxy reconstruction & tenant-scoped replay defense."""
        if not tenant_id or not tenant_id.strip():
            return False
        signature = headers.get("X-Twilio-Signature") or headers.get("x-twilio-signature") or ""
        req_ts = timestamp
        if req_ts is None:
            raw_ts = headers.get("X-Twilio-Timestamp") or headers.get("x-twilio-timestamp")
            if raw_ts:
                try:
                    req_ts = float(raw_ts)
                except ValueError:
                    return False

        return VoiceSecurityValidator.validate_twilio_signature(
            url=url,
            post_data=post_data,
            signature=signature,
            auth_token=self._auth_token,
            timestamp=req_ts,
            tenant_id=tenant_id.strip(),
            headers=headers,
            client_ip=client_ip,
            trusted_proxies=trusted_proxies,
        )

    def parse_inbound_call(self, payload: Dict[str, Any], tenant_id: str, agent_id: str) -> CallSessionInfo:
        call_sid = payload.get("CallSid", "unknown-sid")
        from_num = payload.get("From", "unknown-from")
        to_num = payload.get("To", "unknown-to")
        direction = CallDirection.INBOUND if payload.get("Direction") != "outbound-api" else CallDirection.OUTBOUND

        return CallSessionInfo(
            call_sid=call_sid,
            carrier=self.carrier_name,
            from_number=from_num,
            to_number=to_num,
            direction=direction,
            status=CallStatus.RINGING,
            tenant_id=tenant_id,
            agent_id=agent_id,
        )

    def generate_inbound_response(
        self,
        session: CallSessionInfo,
        stream_url: str,
        *,
        custom_parameters: Optional[Dict[str, str]] = None,
        include_correlation_params: bool = True,
    ) -> Tuple[str, str]:
        """
        Generates documented Twilio `<Connect><Stream>` TwiML with XML escaping.
        Per Twilio Media Streams docs, WebSocket URLs MUST NOT carry secret/capability
        query parameters; capabilities and correlation pass through nested `<Parameter>`.
        """
        parsed = urlparse((stream_url or "").strip())
        if parsed.scheme not in ("ws", "wss") or not parsed.netloc:
            raise ValueError("Twilio <Stream url> must be a valid ws:// or wss:// URL.")
        forbidden_qs = {"token", "auth", "edge_token", "access_token", "authorization", "capability", "cap", "nexus_cap", "secret", "key"}
        if parsed.query:
            q_keys = {k.lower() for k in parse_qs(parsed.query, keep_blank_values=True)}
            if (q_keys & forbidden_qs) or custom_parameters is not None:
                raise ValueError("Twilio <Stream url> must not contain query-string tokens or parameters.")

        params: Dict[str, str] = {}
        if include_correlation_params:
            params["call_sid"] = str(session.call_sid)
            params["tenant_id"] = str(session.tenant_id)
            params["agent_id"] = str(session.agent_id)
        if custom_parameters:
            for k, v in custom_parameters.items():
                key_s = str(k).strip()
                val_s = str(v).strip()
                if not key_s or not val_s:
                    raise ValueError(f"Twilio <Parameter> '{key_s}' must be non-empty.")
                if len(key_s) + len(val_s) >= 500:
                    raise ValueError(f"Twilio <Parameter> '{key_s}' exceeds documented 500-char limit.")
                params[key_s] = val_s

        def _xml_attr(val: str) -> str:
            return _xml_escape(str(val), {'"': "&quot;", "'": "&apos;"})

        param_lines = "\n".join(
            f'      <Parameter name="{_xml_attr(k)}" value="{_xml_attr(v)}"/>'
            for k, v in params.items()
        )
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            "  <Connect>\n"
            f'    <Stream url="{_xml_attr(stream_url.strip())}">\n'
            f"{param_lines}\n"
            "    </Stream>\n"
            "  </Connect>\n"
            "</Response>"
        )
        return twiml, "application/xml"

    def parse_status_callback(self, payload: Dict[str, Any]) -> Tuple[str, CallStatus]:
        call_sid = payload.get("CallSid", "")
        status_raw = payload.get("CallStatus", "").lower()

        status_map = {
            "queued": CallStatus.QUEUED,
            "initiated": CallStatus.QUEUED,
            "ringing": CallStatus.RINGING,
            "in-progress": CallStatus.IN_PROGRESS,
            "completed": CallStatus.COMPLETED,
            "busy": CallStatus.BUSY,
            "no-answer": CallStatus.NO_ANSWER,
            "failed": CallStatus.FAILED,
            "canceled": CallStatus.CANCELED,
        }
        return call_sid, status_map.get(status_raw, CallStatus.FAILED)

    def construct_outbound_call_request(
        self, request: OutboundCallRequest, credentials: Optional[TwilioCredentials] = None
    ) -> Dict[str, Any]:
        """Constructs an unexecuted HTTP POST payload and headers for Twilio REST API Calls endpoint."""
        creds = credentials or TwilioCredentials(
            account_sid=self._account_sid,
            auth_token=self._auth_token,
            from_phone_number=request.from_number,
        )

        auth_raw = f"{creds.account_sid}:{creds.auth_token}".encode("utf-8")
        auth_header = f"Basic {base64.b64encode(auth_raw).decode('utf-8')}"

        stream_url = request.media_stream_url or "wss://voice.nexus-agent.internal/ws/twilio/media"
        twiml_payload = (
            f"<Response><Connect><Stream url=\"{stream_url}\">"
            f"<Parameter name=\"call_sid\" value=\"{request.idempotency_key}\"/>"
            f"<Parameter name=\"tenant_id\" value=\"{request.tenant_id}\"/>"
            f"<Parameter name=\"agent_id\" value=\"{request.agent_id}\"/>"
            f"</Stream></Connect></Response>"
        )

        url = f"https://api.twilio.com/2010-04-01/Accounts/{creds.account_sid}/Calls.json"
        body_params = {
            "To": request.to_number,
            "From": creds.from_phone_number or request.from_number,
            "Twiml": twiml_payload,
            "StatusCallback": creds.status_callback_url or "https://voice.nexus-agent.internal/api/v1/telephony/twilio/callback",
            "StatusCallbackEvent": ["initiated", "ringing", "answered", "completed"],
            "StatusCallbackMethod": "POST",
            "Timeout": "30",
        }

        return {
            "method": "POST",
            "url": url,
            "headers": {
                "Authorization": auth_header,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            "body": body_params,
        }

    def classify_carrier_error(
        self, status_code: int, error_code: Optional[str] = None, response_body: str = ""
    ) -> Tuple[TelephonyErrorCategory, bool]:
        """Classifies carrier HTTP and Twilio error codes.
        
        Returns (TelephonyErrorCategory, is_retryable).
        """
        # Ambiguous timeout check
        if status_code == 504:
            return TelephonyErrorCategory.AMBIGUOUS_TIMEOUT, False

        # Known Twilio error codes
        # 21211: Invalid 'To' Phone Number, 21212: Invalid 'From' Phone Number
        # 21408: Permission not granted to call country (IRSF / international fraud block)
        # 21614: 'To' number is not mobile (SMS), 13224: TwiML error
        code_str = str(error_code or "")
        if code_str in ("21408", "21401", "21421"):
            return TelephonyErrorCategory.POLICY_VIOLATION, False
        if code_str in ("21211", "21212", "21614", "21214", "21217"):
            return TelephonyErrorCategory.FATAL_CLIENT_ERROR, False

        # HTTP status code fallback
        if status_code in (400, 401, 403, 404, 422):
            return TelephonyErrorCategory.FATAL_CLIENT_ERROR, False
        if status_code == 429:
            return TelephonyErrorCategory.RETRYABLE_SERVER_ERROR, True
        if status_code in (500, 502, 503):
            return TelephonyErrorCategory.RETRYABLE_SERVER_ERROR, True

        return TelephonyErrorCategory.FATAL_CLIENT_ERROR, False

    def evaluate_outbound_compliance(
        self,
        request: OutboundCallRequest,
        reference_dt: Optional[datetime] = None,
        consent_record: Optional[Any] = None,
        opt_out_requested: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        from src.telephony.compliance import (
            CallClassification,
            CallPurpose,
            ComplianceContext,
            ConsentProvenance,
            ConsentRecord,
            NumberingSeries,
            ScrubbingProvenance,
        )
        repo_opted_out = False
        if self.telephony_repo and hasattr(self.telephony_repo, "is_recipient_opted_out"):
            repo_opted_out = self.telephony_repo.is_recipient_opted_out(request.tenant_id, request.to_number)
        effective_consent = consent_record or ConsentRecord(
            consent_id=f"cons-{request.idempotency_key}",
            recipient_number=request.to_number,
            provenance=ConsentProvenance.EXISTING_BUSINESS_RELATIONSHIP,
            granted_at=time.time(),
        )
        ctx = ComplianceContext(
            recipient_number=request.to_number,
            tenant_id=request.tenant_id,
            call_purpose=CallPurpose.SERVICE_NOTIFICATION,
            classification=CallClassification.SERVICE_IMPLICIT,
            numbering_series=NumberingSeries.GLOBAL_E164,
            sender_id=request.from_number,
            consent=effective_consent,
            scrubbing_provenance=ScrubbingProvenance.UNVERIFIED_PENDING_GATEWAY,
            opt_out_requested=bool(opt_out_requested or repo_opted_out),
        )
        decision = self.compliance_evaluator.evaluate(ctx, reference_dt=reference_dt)
        if not decision.permitted:
            return False, f"{decision.rejection_code}: {decision.rejection_reason}"
        return True, None

    def dispatch_outbound_call_http(
        self,
        request: OutboundCallRequest,
        credentials: TwilioCredentials,
        reference_dt: Optional[datetime] = None,
        consent_record: Optional[Any] = None,
        opt_out_requested: bool = False,
        idempotency_manager: Optional[TelephonyIdempotencyManager] = None,
    ) -> OutboundCallResult:
        """
        Structured Twilio REST outbound dispatch using injectable HTTP client.
        Enforces TelecomComplianceEvaluator, durable idempotency, and never makes live calls unless wired.
        """
        permitted, comp_reason = self.evaluate_outbound_compliance(
            request, reference_dt=reference_dt, consent_record=consent_record, opt_out_requested=opt_out_requested
        )
        if not permitted:
            return OutboundCallResult(
                success=False,
                error_category=TelephonyErrorCategory.POLICY_VIOLATION,
                error_message=comp_reason or "Outbound call denied by compliance policy.",
            )

        im = idempotency_manager or TelephonyIdempotencyManager()
        registered, reject_reason, _ = im.register_dispatch_attempt(request, carrier=self.carrier_name)
        if not registered:
            return OutboundCallResult(
                success=False,
                error_category=TelephonyErrorCategory.FATAL_CLIENT_ERROR,
                error_message=reject_reason or "Duplicate outbound request rejected by idempotency control.",
            )

        req_payload = self.construct_outbound_call_request(request, credentials)
        if self._http_client is None:
            if not self.emulator_mode:
                raise RuntimeError("TwilioAdapter HTTP transport is not configured and emulator_mode=False.")
            return self.simulate_outbound_call(
                request,
                credentials=credentials,
                idempotency_manager=im,
                reference_dt=reference_dt,
            )

        try:
            resp = self._http_client.post(
                req_payload["url"],
                data=req_payload["body"],
                auth=(credentials.account_sid, credentials.auth_token),
                timeout=10.0,
            )
            if resp.status_code >= 400:
                cat, _ = self.classify_carrier_error(resp.status_code, response_body=resp.text)
                im.record_dispatch_result(request.idempotency_key, is_definitive_success=False, error_message=f"HTTP {resp.status_code}")
                return OutboundCallResult(success=False, error_category=cat, error_message=f"Carrier HTTP {resp.status_code}")
            body = resp.json()
            sid = body.get("sid")
            im.record_dispatch_result(request.idempotency_key, is_definitive_success=True, carrier_call_sid=sid)
            return OutboundCallResult(
                success=True,
                call_sid=sid,
                status=CallStatus.QUEUED,
                carrier_request_payload=req_payload,
                raw_response=body,
            )
        except Exception as exc:
            err_str = str(exc)
            is_timeout = "timeout" in err_str.lower() or isinstance(exc, TimeoutError)
            im.record_dispatch_result(
                request.idempotency_key,
                is_definitive_success=False,
                is_ambiguous_timeout=is_timeout,
                error_message=err_str,
            )
            return OutboundCallResult(
                success=False,
                is_ambiguous_timeout=is_timeout,
                error_category=TelephonyErrorCategory.AMBIGUOUS_TIMEOUT if is_timeout else TelephonyErrorCategory.RETRYABLE_SERVER_ERROR,
                error_message=err_str,
            )

    def simulate_outbound_call(
        self,
        request: OutboundCallRequest,
        credentials: Optional[TwilioCredentials] = None,
        mock_response: Optional[Dict[str, Any]] = None,
        mock_error: Optional[Exception] = None,
        idempotency_manager: Optional[TelephonyIdempotencyManager] = None,
        reference_dt: Optional[datetime] = None,
        consent_record: Optional[Any] = None,
        opt_out_requested: bool = False,
    ) -> OutboundCallResult:
        """Simulates Twilio outbound call dispatch with unified TelecomComplianceEvaluator and idempotency checks."""
        # 1. Unified Telecom Compliance Evaluation
        allowed, reason = self.evaluate_outbound_compliance(
            request, reference_dt=reference_dt, consent_record=consent_record, opt_out_requested=opt_out_requested
        )
        if not allowed:
            return OutboundCallResult(
                success=False,
                error_category=TelephonyErrorCategory.POLICY_VIOLATION,
                error_message=reason or "Outbound call rejected by telecom compliance.",
            )

        # 3. Idempotency registration
        im = idempotency_manager or TelephonyIdempotencyManager()
        registered, reject_reason, record = im.register_dispatch_attempt(request, carrier=self.carrier_name)
        if not registered:
            return OutboundCallResult(
                success=False,
                error_category=TelephonyErrorCategory.FATAL_CLIENT_ERROR,
                error_message=reject_reason or "Duplicate outbound request rejected by idempotency control.",
            )

        # 4. Construct unexecuted request payload
        req_payload = self.construct_outbound_call_request(request, credentials)

        # 5. Handle simulated error
        if mock_error is not None:
            err_msg = str(mock_error)
            # Check for timeout
            if isinstance(mock_error, (TimeoutError, ConnectionError)) or "timeout" in err_msg.lower():
                im.record_dispatch_result(
                    idempotency_key=request.idempotency_key,
                    is_definitive_success=False,
                    is_ambiguous_timeout=True,
                    error_message=err_msg,
                )
                return OutboundCallResult(
                    success=False,
                    is_ambiguous_timeout=True,
                    error_category=TelephonyErrorCategory.AMBIGUOUS_TIMEOUT,
                    error_message=f"Ambiguous carrier timeout: {err_msg}. Redial strictly blocked.",
                    carrier_request_payload=req_payload,
                )
            else:
                im.record_dispatch_result(
                    idempotency_key=request.idempotency_key,
                    is_definitive_success=False,
                    is_ambiguous_timeout=False,
                    error_message=err_msg,
                )
                return OutboundCallResult(
                    success=False,
                    error_category=TelephonyErrorCategory.FATAL_CLIENT_ERROR,
                    error_message=err_msg,
                    carrier_request_payload=req_payload,
                )

        # 6. Handle simulated mock response
        resp = mock_response or {}
        status_code = resp.get("status_code", 201)

        if 200 <= status_code < 300:
            call_sid = resp.get("sid", f"CA{uuid.uuid4().hex[:30]}")
            im.record_dispatch_result(
                idempotency_key=request.idempotency_key,
                is_definitive_success=True,
                carrier_call_sid=call_sid,
            )
            return OutboundCallResult(
                success=True,
                call_sid=call_sid,
                status=CallStatus.QUEUED,
                carrier_request_payload=req_payload,
                raw_response=resp,
            )
        else:
            err_code = resp.get("code")
            category, _ = self.classify_carrier_error(status_code, err_code, json.dumps(resp))
            is_timeout = category == TelephonyErrorCategory.AMBIGUOUS_TIMEOUT
            im.record_dispatch_result(
                idempotency_key=request.idempotency_key,
                is_definitive_success=False,
                is_ambiguous_timeout=is_timeout,
                error_message=resp.get("message", "Carrier error"),
            )
            return OutboundCallResult(
                success=False,
                is_ambiguous_timeout=is_timeout,
                error_category=category,
                error_message=resp.get("message", "Carrier error"),
                carrier_request_payload=req_payload,
                raw_response=resp,
            )

    def reconcile_call_status(
        self,
        idempotency_key: str,
        call_sid: Optional[str],
        credentials: Optional[TwilioCredentials] = None,
        mock_carrier_query: Optional[Dict[str, Any]] = None,
        idempotency_manager: Optional[TelephonyIdempotencyManager] = None,
    ) -> ReconciliationResult:
        """Reconciles ambiguous timeout state with carrier status before releasing recipient locks."""
        im = idempotency_manager or TelephonyIdempotencyManager()
        query_result = mock_carrier_query or {}
        carrier_status = query_result.get("status", "unknown").lower()
        verified_sid = query_result.get("sid", call_sid)

        status_map = {
            "queued": CallStatus.QUEUED,
            "initiated": CallStatus.QUEUED,
            "ringing": CallStatus.RINGING,
            "in-progress": CallStatus.IN_PROGRESS,
            "completed": CallStatus.COMPLETED,
            "busy": CallStatus.BUSY,
            "no-answer": CallStatus.NO_ANSWER,
            "failed": CallStatus.FAILED,
            "canceled": CallStatus.CANCELED,
        }
        final_call_status = status_map.get(carrier_status, CallStatus.FAILED)

        reconciled, notes = im.reconcile_ambiguous_call(
            idempotency_key=idempotency_key,
            confirmed_carrier_status=carrier_status,
            carrier_call_sid=verified_sid,
        )

        action = (
            "confirmed_established_locked"
            if final_call_status in (CallStatus.QUEUED, CallStatus.RINGING, CallStatus.IN_PROGRESS)
            else "confirmed_never_dialed_unlocked"
        )

        return ReconciliationResult(
            reconciled=reconciled,
            idempotency_key=idempotency_key,
            call_sid=verified_sid,
            final_status=final_call_status,
            action_taken=action,
            notes=notes,
        )

    def normalize_lifecycle_event(
        self, raw_payload: Dict[str, Any], tenant_id: str
    ) -> CallLifecycleEvent:
        """Converts raw Twilio webhook payload into sanitized, standardized CallLifecycleEvent."""
        sid, status = self.parse_status_callback(raw_payload)
        # Sanitize metadata to prevent credential leakage
        sanitized_meta = {k: v for k, v in raw_payload.items() if "auth" not in k.lower() and "token" not in k.lower()}
        
        # Redact raw phone numbers in metadata
        if "From" in sanitized_meta:
            f = str(sanitized_meta["From"])
            sanitized_meta["From"] = f[:3] + "..." + f[-4:] if len(f) >= 7 else "***"
        if "To" in sanitized_meta:
            t = str(sanitized_meta["To"])
            sanitized_meta["To"] = t[:3] + "..." + t[-4:] if len(t) >= 7 else "***"

        error_category = None
        error_msg = None
        if status in (CallStatus.FAILED, CallStatus.CANCELED):
            err_code = raw_payload.get("ErrorCode")
            if err_code:
                error_category, _ = self.classify_carrier_error(400, err_code)
                error_msg = f"Twilio error code: {err_code}"

        return CallLifecycleEvent(
            event_id=f"evt_{uuid.uuid4().hex[:16]}",
            call_sid=sid,
            carrier=self.carrier_name,
            tenant_id=tenant_id,
            status=status,
            timestamp=time.time(),
            error_category=error_category,
            error_message=error_msg,
            raw_carrier_metadata=sanitized_meta,
        )

    @classmethod
    def parse_media_stream_event(cls, message_json: str) -> Dict[str, Any]:
        """Parses raw JSON frames received over Twilio Media Streams WebSocket."""
        data = json.loads(message_json)
        event_type = data.get("event")

        if event_type == "start":
            return {
                "event": "start",
                "stream_sid": data.get("streamSid"),
                "call_sid": data.get("start", {}).get("callSid"),
                "custom_params": data.get("start", {}).get("customParameters", {}),
            }
        elif event_type == "media":
            payload_b64 = data.get("media", {}).get("payload", "")
            raw_mulaw = base64.b64decode(payload_b64, validate=True)
            return {
                "event": "media",
                "stream_sid": data.get("streamSid"),
                "chunk": raw_mulaw,
                "timestamp": data.get("media", {}).get("timestamp"),
            }
        elif event_type == "stop":
            return {
                "event": "stop",
                "stream_sid": data.get("streamSid"),
            }
        elif event_type == "mark":
            return {
                "event": "mark",
                "stream_sid": data.get("streamSid"),
                "mark_name": data.get("mark", {}).get("name"),
            }
        return {"event": event_type or "unknown", "raw": data}

    @classmethod
    def build_media_stream_audio_payload(cls, stream_sid: str, raw_mulaw_bytes: bytes) -> str:
        """Formats raw G.711 mu-law audio into Twilio Media Streams JSON packet."""
        b64_audio = base64.b64encode(raw_mulaw_bytes).decode("utf-8")
        return json.dumps({
            "event": "media",
            "streamSid": stream_sid,
            "media": {
                "payload": b64_audio
            }
        })

    @classmethod
    def build_media_stream_clear_payload(cls, stream_sid: str) -> str:
        """Emits Twilio 'clear' packet to instantly dump caller audio buffer on barge-in."""
        return json.dumps({
            "event": "clear",
            "streamSid": stream_sid
        })

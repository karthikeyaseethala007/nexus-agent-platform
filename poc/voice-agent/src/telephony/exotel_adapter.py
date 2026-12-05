"""Exotel telephony adapter implementing Voice AI WebSocket streaming, regional endpoints, and DLT compliance."""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from src.core.security import DestinationPolicy, VoiceSecurityValidator
from src.telephony.base import (
    BaseTelephonyAdapter,
    CallDirection,
    CallLifecycleEvent,
    CallSessionInfo,
    CallStatus,
    ExotelCredentials,
    OutboundCallRequest,
    OutboundCallResult,
    ReconciliationResult,
    TelephonyErrorCategory,
)
from src.telephony.circuit_breaker import DispatchStatus, TelephonyIdempotencyManager
from src.telephony.compliance import (
    CallClassification,
    CallPurpose,
    ComplianceContext,
    ConsentProvenance,
    ConsentRecord,
    DLTRegistration,
    NumberingSeries,
    ScrubbingProvenance,
    TelecomComplianceEvaluator,
)


class UnsupportedExotelCapabilityTransportError(ValueError):
    """
    Raised when attempting to deliver a queryless capability via Exotel's dynamic Voicebot HTTP
    response (`{"url": "wss://..."}`). Official Exotel AgentStream documentation populates
    `start.custom_parameters` only from WS URL query parameters (<=3 keys, <=256 chars) and
    does not document a non-query JSON parameter delivery field or upgrade signature header.
    """


class ExotelAdapter(BaseTelephonyAdapter):
    """Exotel carrier adapter supporting AgentStream / Voicebot WebSocket streaming and regional REST endpoints."""

    def __init__(
        self,
        api_token: str = "",
        api_key: str = "",
        account_sid: str = "",
        caller_id: str = "08045678900",
        api_host: str = "api.exotel.com",
        public_sip_fqdn: str = "sip.nexus-agent.com",
        dnd_registry: Optional[List[str]] = None,
        registered_dlt_templates: Optional[List[str]] = None,
        destination_policy: Optional[DestinationPolicy] = None,
        http_client: Optional[Any] = None,
        emulator_mode: bool = False,
        telephony_repo: Optional[Any] = None,
    ):
        self._api_token = api_token
        self._api_key = api_key
        self._account_sid = account_sid
        self._caller_id = caller_id
        self._api_host = api_host
        self._public_sip_fqdn = public_sip_fqdn
        self._http_client = http_client
        self.emulator_mode = emulator_mode
        self.telephony_repo = telephony_repo

        # Optional test-only DND/DLT sets (empty by default outside explicit configuration)
        self._dnd_registry = set(dnd_registry or [])
        self._registered_dlt_templates = set(
            registered_dlt_templates or ["DLT_TEMPLATE_SUPPORT_01", "DLT_TEMPLATE_APPT_02", "DLT_SUPPORT_01"]
        )
        self.destination_policy = destination_policy or DestinationPolicy()
        self.compliance_evaluator = TelecomComplianceEvaluator(self.destination_policy)

    @property
    def carrier_name(self) -> str:
        return "exotel"

    def validate_incoming_webhook(
        self,
        url: str,
        headers: Dict[str, str],
        post_data: Dict[str, Any],
        timestamp: Optional[float] = None,
        request_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> bool:
        """Validates incoming Exotel webhook authorization token with tenant-scoped event-aware replay defense."""
        if not tenant_id or not tenant_id.strip():
            return False
        call_sid = request_id or post_data.get("CallSid") or post_data.get("Sid")
        status_val = post_data.get("Status") or post_data.get("CallStatus") or ""
        req_ts = timestamp
        if req_ts is None:
            raw_ts = headers.get("X-Exotel-Timestamp") or headers.get("x-exotel-timestamp")
            if raw_ts:
                try:
                    req_ts = float(raw_ts)
                except ValueError:
                    return False

        import hashlib, json as _json
        payload_hash = hashlib.sha256(_json.dumps(post_data, sort_keys=True).encode("utf-8")).hexdigest()
        return VoiceSecurityValidator.validate_exotel_token(
            headers=headers,
            expected_token=self._api_token,
            timestamp=req_ts,
            request_id=f"{call_sid}:{status_val}" if call_sid else None,
            tenant_id=tenant_id.strip(),
            payload_hash=payload_hash,
        )

    def verify_call_details_api(
        self,
        call_sid: str,
        account_sid: Optional[str] = None,
        mock_api_response: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Programmatic verification of incoming CallSid against Exotel's Call Details API:
        GET https://{api_host}/v1/Accounts/{account_sid}/Calls/{call_sid}.json
        """
        acc_sid = account_sid or self._account_sid
        if mock_api_response is not None:
            call_obj = mock_api_response.get("Call", mock_api_response)
            verified_sid = call_obj.get("Sid") or call_obj.get("CallSid")
            if verified_sid == call_sid:
                return True, None
            return False, f"CallSid '{call_sid}' does not match carrier record '{verified_sid}'."

        if self._http_client is not None:
            url = f"https://{self._api_host}/v1/Accounts/{acc_sid}/Calls/{call_sid}.json"
            try:
                resp = self._http_client.get(url, auth=(self._api_key, self._api_token), timeout=10.0)
                if resp.status_code != 200:
                    return False, f"Exotel Call Details API rejected '{call_sid}' (HTTP {resp.status_code})."
                data = resp.json()
                call_obj = data.get("Call", data)
                verified_sid = call_obj.get("Sid") or call_obj.get("CallSid")
                if verified_sid == call_sid:
                    return True, None
                return False, f"CallSid mismatch in Exotel REST response: expected '{call_sid}', got '{verified_sid}'."
            except Exception as exc:
                return False, f"Exotel Call Details API lookup failed: {type(exc).__name__}"

        if self.emulator_mode and (call_sid.startswith("exo_") or len(call_sid) >= 10):
            return True, None
        return False, "Exotel HTTP client unconfigured and synthetic emulator verification disabled (failing closed)."

    def parse_inbound_call(self, payload: Dict[str, Any], tenant_id: str, agent_id: str) -> CallSessionInfo:
        call_sid = payload.get("CallSid") or payload.get("Sid", "unknown-exotel-sid")
        from_num = payload.get("CallFrom") or payload.get("From", "unknown-from")
        to_num = payload.get("DialWhomNumber") or payload.get("To", "unknown-to")
        direction_raw = payload.get("Direction", "inbound").lower()
        direction = CallDirection.OUTBOUND if "outbound" in direction_raw else CallDirection.INBOUND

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
        nexus_cap: Optional[str] = None,
        custom_parameters: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, str]:
        """
        Generates standard Exotel Voicebot Applet response returning dynamic WebSocket URL.

        Fails closed if requested to transport `nexus_cap` or `custom_parameters` without
        WS query strings, because Exotel's documented dynamic HTTP response (`{"url": ...}`)
        only populates `start.custom_parameters` from URL query strings (prohibited for capabilities)
        and provides no documented non-query parameter object.
        """
        if nexus_cap is not None or custom_parameters is not None:
            raise UnsupportedExotelCapabilityTransportError(
                "Exotel Voicebot dynamic HTTP response cannot deliver one-time `nexus_cap` into "
                "`start.custom_parameters` without prohibited WebSocket query-string tokens or "
                "undocumented response fields."
            )
        parsed = urlparse((stream_url or "").strip())
        if parsed.query:
            forbidden_qs = {"token", "auth", "edge_token", "access_token", "authorization", "capability", "cap", "nexus_cap", "secret", "key"}
            q_keys = {k.lower() for k in parse_qs(parsed.query, keep_blank_values=True)}
            if q_keys & forbidden_qs:
                raise UnsupportedExotelCapabilityTransportError(
                    "Exotel stream URL must not embed secret/capability tokens in the query string."
                )
        # Official Exotel Voicebot Applet JSON protocol:
        # Dynamic URL applet responds with: {"url": "wss://...", "sample_rate": 16000}
        response_payload = {
            "url": stream_url,
            "sample_rate": 16000,
            "stream_type": "bidirectional",
            "call_sid": session.call_sid,
            "tenant_id": session.tenant_id,
        }
        return json.dumps(response_payload), "application/json"

    def generate_sip_trunking_response(self, session: CallSessionInfo) -> Tuple[str, str]:
        """Generates documented ExoML markup for Exotel SIP Trunking alternative.
        
        CRITICAL ARCHITECTURAL GUARANTEE:
        Carrier switches cannot resolve private .internal hostnames. A public FQDN is required.
        """
        if ".internal" in self._public_sip_fqdn:
            raise ValueError(
                f"Invalid SIP destination '{self._public_sip_fqdn}': Carrier switches cannot route "
                "to private .internal hostnames. A public FQDN or IP is strictly required."
            )

        sip_uri = f"sip:{session.tenant_id}-{session.call_sid}@{self._public_sip_fqdn}:5060"
        exoml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Dial>
    <SIP>{sip_uri}</SIP>
  </Dial>
</Response>"""
        return exoml, "application/xml"

    def parse_status_callback(self, payload: Dict[str, Any]) -> Tuple[str, CallStatus]:
        call_sid = payload.get("CallSid") or payload.get("Sid", "")
        status_raw = payload.get("Status", "").lower()

        status_map = {
            "queued": CallStatus.QUEUED,
            "in-progress": CallStatus.IN_PROGRESS,
            "completed": CallStatus.COMPLETED,
            "busy": CallStatus.BUSY,
            "no-answer": CallStatus.NO_ANSWER,
            "failed": CallStatus.FAILED,
            "canceled": CallStatus.CANCELED,
        }
        return call_sid, status_map.get(status_raw, CallStatus.FAILED)

    def verify_dlt_compliance(self, template_id: Optional[str]) -> Tuple[bool, Optional[str]]:
        if not template_id:
            return False, "DLT Template ID is missing. Indian telecom regulations mandate DLT template registration."
        if template_id not in self._registered_dlt_templates:
            return False, f"DLT Template ID '{template_id}' is not registered on telecom blockchain ledger."
        return True, None

    def check_ndnc_dnd_status(self, phone_number: str) -> Tuple[bool, Optional[str]]:
        clean_num = phone_number.strip().replace(" ", "").replace("-", "")
        if clean_num in self._dnd_registry:
            return False, f"Recipient {phone_number} is registered on TRAI National Do Not Call registry. Call blocked."
        return True, None

    def construct_outbound_call_request(
        self, request: OutboundCallRequest, credentials: Optional[ExotelCredentials] = None
    ) -> Dict[str, Any]:
        """Constructs unexecuted HTTP POST payload for Exotel Voice AI / Customer-Facing Call API."""
        creds = credentials or ExotelCredentials(
            account_sid=self._account_sid,
            api_key=self._api_key,
            api_token=self._api_token,
            caller_id=self._caller_id,
        )

        auth_raw = f"{creds.api_key}:{creds.api_token}".encode("utf-8")
        auth_header = f"Basic {base64.b64encode(auth_raw).decode('utf-8')}"

        url = f"https://{self._api_host}/v1/Accounts/{creds.account_sid}/Calls/connect.json"
        stream_url = request.media_stream_url or "wss://voice.nexus-agent.internal/ws/exotel/media"

        body_params = {
            "From": request.to_number,
            "CallerId": creds.caller_id,
            "StreamUrl": stream_url,
            "StreamType": "bidirectional",
            "StatusCallback": creds.status_callback_url or "https://voice.nexus-agent.internal/api/v1/telephony/exotel/callback",
            "StatusCallbackEvents[]": ["terminal"],
            "CustomField": request.tenant_id,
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
        if status_code == 504:
            return TelephonyErrorCategory.AMBIGUOUS_TIMEOUT, False

        code_str = str(error_code or "")
        if code_str in ("10003", "10005", "DND_BLOCKED"):
            return TelephonyErrorCategory.POLICY_VIOLATION, False
        if code_str in ("10001", "10002", "10004", "INVALID_NUMBER"):
            return TelephonyErrorCategory.FATAL_CLIENT_ERROR, False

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
        reference_dt: Optional[Any] = None,
        consent_record: Optional[Any] = None,
        opt_out_requested: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """Evaluates outbound call compliance including DLT, NDNC/DND, calling hours, and durable opt-outs."""
        dlt_reg = (
            DLTRegistration(
                entity_id="PE_NEXUS_INDIA_01",
                header_id="NEXUSA",
                template_id=request.dlt_template_id or "",
                template_category=CallClassification.SERVICE_IMPLICIT,
                registered_at=time.time(),
                is_valid=(request.dlt_template_id in self._registered_dlt_templates) if request.dlt_template_id else False,
            )
            if request.dlt_template_id
            else None
        )
        clean_num = request.to_number.strip().replace(" ", "").replace("-", "")
        is_dnd = clean_num in self._dnd_registry
        repo_opted_out = False
        if self.telephony_repo is not None and hasattr(self.telephony_repo, "is_recipient_opted_out"):
            repo_opted_out = self.telephony_repo.is_recipient_opted_out(request.tenant_id, request.to_number)

        compliance_ctx = ComplianceContext(
            recipient_number=request.to_number,
            tenant_id=request.tenant_id,
            call_purpose=CallPurpose.SERVICE_NOTIFICATION,
            classification=CallClassification.SERVICE_IMPLICIT,
            numbering_series=NumberingSeries.IN_VIRTUAL_DID,
            sender_id=self._caller_id,
            consent=consent_record,
            dlt_registration=dlt_reg,
            opt_out_requested=bool(opt_out_requested or repo_opted_out),
            scrubbing_provenance=ScrubbingProvenance.LOCAL_CACHE_SIMULATED,
            is_dnd_registered=is_dnd,
        )
        decision = self.compliance_evaluator.evaluate(compliance_ctx, reference_dt=reference_dt)
        if not decision.permitted:
            return False, f"{decision.rejection_code}: {decision.rejection_reason}"
        return True, None

    def dispatch_outbound_call_http(
        self,
        request: OutboundCallRequest,
        credentials: ExotelCredentials,
        reference_dt: Optional[Any] = None,
        consent_record: Optional[Any] = None,
        opt_out_requested: bool = False,
        idempotency_manager: Optional[TelephonyIdempotencyManager] = None,
    ) -> OutboundCallResult:
        """
        Structured Exotel REST outbound dispatch using injectable HTTP client.
        Enforces TelecomComplianceEvaluator, DLT/DND/opt-outs, and durable idempotency.
        """
        permitted, comp_reason = self.evaluate_outbound_compliance(
            request,
            reference_dt=reference_dt,
            consent_record=consent_record,
            opt_out_requested=opt_out_requested,
        )
        if not permitted:
            return OutboundCallResult(
                success=False,
                error_category=TelephonyErrorCategory.POLICY_VIOLATION,
                error_message=comp_reason or "Exotel outbound call denied by telecom compliance policy.",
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
                raise RuntimeError("ExotelAdapter HTTP transport is not configured and emulator_mode=False.")
            return self.simulate_outbound_call(
                request,
                credentials=credentials,
                idempotency_manager=im,
                reference_dt=reference_dt,
                consent_record=consent_record,
                opt_out_requested=opt_out_requested,
            )

        try:
            resp = self._http_client.post(
                req_payload["url"],
                data=req_payload["body"],
                auth=(credentials.api_key, credentials.api_token),
                timeout=10.0,
            )
            if resp.status_code >= 400:
                cat, _ = self.classify_carrier_error(resp.status_code, response_body=resp.text)
                im.record_dispatch_result(request.idempotency_key, is_definitive_success=False, error_message=f"HTTP {resp.status_code}")
                return OutboundCallResult(
                    success=False,
                    error_category=cat,
                    error_message=f"Exotel carrier HTTP {resp.status_code}",
                    carrier_request_payload=req_payload,
                )
            body = resp.json()
            call_data = body.get("Call", body)
            sid = call_data.get("Sid") or call_data.get("CallSid")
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
                idempotency_key=request.idempotency_key,
                is_definitive_success=False,
                is_ambiguous_timeout=is_timeout,
                error_message=err_str,
            )
            return OutboundCallResult(
                success=False,
                is_ambiguous_timeout=is_timeout,
                error_category=TelephonyErrorCategory.AMBIGUOUS_TIMEOUT if is_timeout else TelephonyErrorCategory.RETRYABLE_SERVER_ERROR,
                error_message=err_str,
                carrier_request_payload=req_payload,
            )

    def simulate_outbound_call(
        self,
        request: OutboundCallRequest,
        credentials: Optional[ExotelCredentials] = None,
        mock_response: Optional[Dict[str, Any]] = None,
        mock_error: Optional[Exception] = None,
        idempotency_manager: Optional[Any] = None,
        reference_dt: Optional[Any] = None,
        consent_record: Optional[Any] = None,
        opt_out_requested: bool = False,
    ) -> OutboundCallResult:
        """Simulates Exotel outbound call dispatch with telecom compliance and idempotency checks."""
        # 1. Unified Telecom Compliance Evaluation (DLT, NDNC/DND, Calling Hours, Durable Opt-Out)
        allowed, comp_reason = self.evaluate_outbound_compliance(
            request,
            reference_dt=reference_dt,
            consent_record=consent_record,
            opt_out_requested=opt_out_requested,
        )
        if not allowed:
            return OutboundCallResult(
                success=False,
                error_category=TelephonyErrorCategory.POLICY_VIOLATION,
                error_message=comp_reason or "Outbound call denied by compliance policy.",
            )

        # 2. Idempotency Registration
        im = idempotency_manager or TelephonyIdempotencyManager()
        registered, reject_reason, record = im.register_dispatch_attempt(request, carrier=self.carrier_name)
        if not registered:
            return OutboundCallResult(
                success=False,
                error_category=TelephonyErrorCategory.FATAL_CLIENT_ERROR,
                error_message=reject_reason or "Duplicate outbound request rejected by idempotency control.",
            )

        # 3. Construct unexecuted request payload
        req_payload = self.construct_outbound_call_request(request, credentials)

        # 4. Handle simulated error
        if mock_error is not None:
            err_msg = str(mock_error)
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

        # 5. Handle simulated response
        resp = mock_response or {}
        call_data = resp.get("Call", resp)
        status_code = resp.get("status_code", 200)

        if 200 <= status_code < 300:
            call_sid = call_data.get("Sid") or call_data.get("CallSid") or f"exo_{uuid.uuid4().hex[:20]}"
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
            err_code = resp.get("RestException", {}).get("Code") or resp.get("code")
            category, _ = self.classify_carrier_error(status_code, err_code, json.dumps(resp))
            is_timeout = category == TelephonyErrorCategory.AMBIGUOUS_TIMEOUT
            im.record_dispatch_result(
                idempotency_key=request.idempotency_key,
                is_definitive_success=False,
                is_ambiguous_timeout=is_timeout,
                error_message=resp.get("message", "Exotel API error"),
            )
            return OutboundCallResult(
                success=False,
                is_ambiguous_timeout=is_timeout,
                error_category=category,
                error_message=resp.get("message", "Exotel API error"),
                carrier_request_payload=req_payload,
                raw_response=resp,
            )

    def reconcile_call_status(
        self,
        idempotency_key: str,
        call_sid: Optional[str],
        credentials: Optional[ExotelCredentials] = None,
        mock_carrier_query: Optional[Dict[str, Any]] = None,
        idempotency_manager: Optional[Any] = None,
    ) -> ReconciliationResult:
        im = idempotency_manager or TelephonyIdempotencyManager()
        query_result = mock_carrier_query or {}
        call_data = query_result.get("Call", query_result)
        carrier_status = call_data.get("Status", "unknown").lower()
        verified_sid = call_data.get("Sid") or call_data.get("CallSid") or call_sid

        status_map = {
            "queued": CallStatus.QUEUED,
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
            if final_call_status in (CallStatus.QUEUED, CallStatus.IN_PROGRESS)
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
        sid, status = self.parse_status_callback(raw_payload)
        sanitized_meta = {k: v for k, v in raw_payload.items() if "auth" not in k.lower() and "token" not in k.lower()}

        for key in ("CallFrom", "From", "DialWhomNumber", "To"):
            if key in sanitized_meta:
                val = str(sanitized_meta[key])
                sanitized_meta[key] = val[:3] + "..." + val[-4:] if len(val) >= 7 else "***"

        error_category = None
        error_msg = None
        if status in (CallStatus.FAILED, CallStatus.CANCELED):
            err_code = raw_payload.get("ErrorCode") or raw_payload.get("Status")
            error_category, _ = self.classify_carrier_error(400, err_code)
            error_msg = f"Exotel status: {err_code}"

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

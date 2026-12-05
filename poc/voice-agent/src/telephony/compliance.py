"""Telecom regulatory compliance domain model and policy evaluation engine.

Separates policy evaluation from carrier execution. Explicitly represents:
- Call purpose & classification (promotional vs service vs transactional)
- Sender registration & numbering series
- Recipient consent & provenance
- Recipient preference and opt-out state
- DLT registration & content template information (TRAI/India)
- Verification status and provenance (does not claim live NDNC unless genuinely verified)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import zoneinfo

from src.core.security import DestinationPolicy, VoiceSecurityValidator


class CallPurpose(str, Enum):
    CUSTOMER_SUPPORT = "customer_support"
    ACCOUNT_SECURITY = "account_security"
    TRANSACTION_UPDATE = "transaction_update"
    APPOINTMENT_REMINDER = "appointment_reminder"
    SERVICE_NOTIFICATION = "service_notification"
    MARKETING_PROMOTIONAL = "marketing_promotional"
    COLLECTIONS = "collections"
    EMERGENCY = "emergency"


class CallClassification(str, Enum):
    TRANSACTIONAL = "transactional"          # OTPs, bank alerts, security alerts
    SERVICE_IMPLICIT = "service_implicit"    # Updates to existing active relationship
    SERVICE_EXPLICIT = "service_explicit"    # Requested reminders, callbacks
    PROMOTIONAL = "promotional"              # Marketing, cross-selling, telemarketing


class ConsentProvenance(str, Enum):
    EXPLICIT_OPT_IN_WRITTEN = "explicit_opt_in_written"
    EXPLICIT_OPT_IN_DIGITAL = "explicit_opt_in_digital"
    EXISTING_BUSINESS_RELATIONSHIP = "existing_business_relationship"
    INBOUND_INQUIRY = "inbound_inquiry"
    NONE_UNVERIFIED = "none_unverified"
    REVOKED = "revoked"


class NumberingSeries(str, Enum):
    US_TOLL_FREE_8XX = "us_toll_free_8xx"
    US_10DLC_LOCAL = "us_10dlc_local"
    IN_140_TELEMARKETING = "in_140_telemarketing"  # Mandatory 140 prefix for telemarketing in India
    IN_VIRTUAL_DID = "in_virtual_did"              # Standard ExoPhone / virtual number
    IN_LANDLINE_LOCAL = "in_landline_local"
    GLOBAL_E164 = "global_e164"


class ScrubbingProvenance(str, Enum):
    """Accurately records the source and verification level of NDNC/DND status."""
    CARRIER_NETWORK_SCRUBBED = "carrier_network_scrubbed"      # Scrubbed by carrier PSTN switch
    TELECOM_BLOCKCHAIN_VERIFIED = "telecom_blockchain_verified"# Verified against DLT registry
    LOCAL_CACHE_SIMULATED = "local_cache_simulated"            # Verified against test cache / local DB
    UNVERIFIED_PENDING_GATEWAY = "unverified_pending_gateway"  # Not yet verified; carrier must scrub


@dataclass
class ConsentRecord:
    consent_id: str
    recipient_number: str
    provenance: ConsentProvenance
    granted_at: float
    expires_at: Optional[float] = None
    opt_out_at: Optional[float] = None
    proof_reference: Optional[str] = None

    def is_active(self, current_time: Optional[float] = None) -> bool:
        now = current_time or time.time()
        if self.opt_out_at is not None and self.opt_out_at <= now:
            return False
        if self.provenance in (ConsentProvenance.NONE_UNVERIFIED, ConsentProvenance.REVOKED):
            return False
        if self.expires_at is not None and self.expires_at < now:
            return False
        return True


@dataclass
class DLTRegistration:
    entity_id: str                          # Principal Entity ID (PE ID)
    header_id: str                          # Sender Header (e.g. "NEXUSA")
    template_id: str                        # Content Template ID
    template_category: CallClassification
    registered_at: float
    is_valid: bool = True


@dataclass
class ComplianceContext:
    recipient_number: str
    tenant_id: str
    call_purpose: CallPurpose
    classification: CallClassification
    numbering_series: NumberingSeries
    sender_id: str
    consent: Optional[ConsentRecord] = None
    dlt_registration: Optional[DLTRegistration] = None
    scrubbing_provenance: ScrubbingProvenance = ScrubbingProvenance.UNVERIFIED_PENDING_GATEWAY
    is_dnd_registered: bool = False
    opt_out_requested: bool = False
    custom_metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ComplianceDecision:
    permitted: bool
    rejection_code: Optional[str] = None
    rejection_reason: Optional[str] = None
    applicable_jurisdiction: str = "UNKNOWN"
    resolved_timezone: Optional[str] = None
    mandated_calling_window: Optional[Tuple[int, int]] = None
    scrubbing_status: ScrubbingProvenance = ScrubbingProvenance.UNVERIFIED_PENDING_GATEWAY
    audit_notes: List[str] = field(default_factory=list)


class TelecomComplianceEvaluator:
    """Evaluates regulatory compliance across jurisdictions (US TCPA and Indian TRAI).
    
    Principles:
    1. Separate policy evaluation from provider execution.
    2. Fail closed: reject when mandatory compliance information is missing or ambiguous.
    3. Accurately report provenance: never claim live registry verification without proof.
    4. Categorized rules: Promotional, Service, and Transactional calls are governed by distinct rules.
    """

    def __init__(self, destination_policy: Optional[DestinationPolicy] = None):
        self.destination_policy = destination_policy or DestinationPolicy()

    def evaluate(
        self,
        context: ComplianceContext,
        reference_dt: Optional[datetime] = None,
    ) -> ComplianceDecision:
        audit_notes: List[str] = []
        clean_num = context.recipient_number.strip().replace(" ", "").replace("-", "")

        # 1. Global Toll Fraud Pattern Check
        dest_ok, fraud_reason = VoiceSecurityValidator.validate_outbound_destination(
            clean_num, self.destination_policy.blocked_patterns
        )
        if not dest_ok:
            return ComplianceDecision(
                permitted=False,
                rejection_code="TOLL_FRAUD_BLOCK",
                rejection_reason=fraud_reason,
                audit_notes=["Destination matches known IRSF/PRS fraud prefix."],
            )

        # 2. Jurisdiction & Timezone Resolution (Fail Closed)
        tz = VoiceSecurityValidator.resolve_recipient_timezone(clean_num)
        if tz is None:
            return ComplianceDecision(
                permitted=False,
                rejection_code="UNRESOLVED_TIMEZONE",
                rejection_reason=(
                    f"Recipient '{context.recipient_number}' cannot be resolved to an unambiguous "
                    "IANA timezone. Outbound dialing blocked to prevent TCPA/TRAI calling-hour violations."
                ),
                audit_notes=["Timezone resolution returned None; failed closed."],
            )

        resolved_tz_name = tz.key
        audit_notes.append(f"Resolved timezone: {resolved_tz_name}")

        # Determine jurisdiction
        is_india = clean_num.startswith("+91")
        is_us_canada = clean_num.startswith("+1")
        jurisdiction = "IN" if is_india else ("US" if is_us_canada else "GLOBAL")

        # 3. Opt-Out Check (Evaluated before calling hours)
        if context.opt_out_requested:
            return ComplianceDecision(
                permitted=False,
                rejection_code="RECIPIENT_OPTED_OUT",
                rejection_reason="Recipient has explicitly opted out of communications.",
                applicable_jurisdiction=jurisdiction,
                resolved_timezone=resolved_tz_name,
                audit_notes=audit_notes,
            )

        # 4. Calling Hours Validation (09:00 - 21:00 recipient local time)
        # Note: Both TCPA (US) and TRAI (India) mandate 09:00 to 21:00 recipient local time.
        now_in_tz = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
        local_hour = now_in_tz.hour

        if not (9 <= local_hour < 21):
            return ComplianceDecision(
                permitted=False,
                rejection_code="OUTSIDE_PERMISSIBLE_CALLING_HOURS",
                rejection_reason=(
                    f"Local time in {resolved_tz_name} is {now_in_tz.strftime('%H:%M')}. "
                    "Permissible calling hours are strictly 09:00 to 21:00 recipient local time."
                ),
                applicable_jurisdiction=jurisdiction,
                resolved_timezone=resolved_tz_name,
                mandated_calling_window=(9, 21),
                audit_notes=audit_notes,
            )

        # 5. Jurisdiction-Specific Evaluations

        # --- A. INDIA (TRAI Telecom Commercial Communications Customer Preference Regulations) ---
        if is_india:
            # India Rule 1: DLT Template Verification
            if context.classification in (CallClassification.PROMOTIONAL, CallClassification.SERVICE_IMPLICIT, CallClassification.SERVICE_EXPLICIT):
                if not context.dlt_registration or not context.dlt_registration.is_valid:
                    return ComplianceDecision(
                        permitted=False,
                        rejection_code="MISSING_DLT_REGISTRATION",
                        rejection_reason="Indian TRAI mandates registered Principal Entity ID and Content Template ID for non-emergency automated calls.",
                        applicable_jurisdiction=jurisdiction,
                        resolved_timezone=resolved_tz_name,
                        audit_notes=audit_notes,
                    )
                audit_notes.append(f"DLT Template ID verified: {context.dlt_registration.template_id}")

            # India Rule 2: Promotional Calls Must Use 140-Series Numbering
            if context.classification == CallClassification.PROMOTIONAL:
                if context.numbering_series != NumberingSeries.IN_140_TELEMARKETING:
                    return ComplianceDecision(
                        permitted=False,
                        rejection_code="INVALID_PROMOTIONAL_NUMBERING_SERIES",
                        rejection_reason=(
                            f"TRAI regulations strictly mandate promotional telemarketing calls originate "
                            f"from allocated 140-series prefixes. Assigned: {context.numbering_series}."
                        ),
                        applicable_jurisdiction=jurisdiction,
                        resolved_timezone=resolved_tz_name,
                        audit_notes=audit_notes,
                    )

                # Promotional Calls Must Have Active Explicit Opt-In
                if not context.consent or not context.consent.is_active():
                    return ComplianceDecision(
                        permitted=False,
                        rejection_code="LACK_OF_PROMOTIONAL_CONSENT",
                        rejection_reason="Promotional calls to Indian recipients require active, verifiable opt-in consent.",
                        applicable_jurisdiction=jurisdiction,
                        resolved_timezone=resolved_tz_name,
                        audit_notes=audit_notes,
                    )

                # Promotional Calls: NDNC / NCPR Check
                if context.is_dnd_registered:
                    return ComplianceDecision(
                        permitted=False,
                        rejection_code="TRAI_NDNC_BLOCKED",
                        rejection_reason="Recipient is registered on the TRAI National Do Not Call registry for promotional calls.",
                        applicable_jurisdiction=jurisdiction,
                        resolved_timezone=resolved_tz_name,
                        scrubbing_status=context.scrubbing_provenance,
                        audit_notes=audit_notes,
                    )

            # Transactional / Service Calls in India: Permitted to DND if active business relationship
            elif context.classification == CallClassification.TRANSACTIONAL:
                audit_notes.append("Transactional call exempt from NDNC scrubbing under TRAI regulations.")

        # --- B. UNITED STATES (TCPA / FCC TSR Regulations) ---
        elif is_us_canada:
            if context.classification == CallClassification.PROMOTIONAL:
                if not context.consent or context.consent.provenance != ConsentProvenance.EXPLICIT_OPT_IN_WRITTEN or not context.consent.is_active():
                    return ComplianceDecision(
                        permitted=False,
                        rejection_code="TCPA_WRITTEN_CONSENT_REQUIRED",
                        rejection_reason="TCPA mandates Prior Express Written Consent for automated promotional/marketing calls.",
                        applicable_jurisdiction=jurisdiction,
                        resolved_timezone=resolved_tz_name,
                        audit_notes=audit_notes,
                    )
            elif context.classification in (CallClassification.SERVICE_IMPLICIT, CallClassification.SERVICE_EXPLICIT):
                if not context.consent or not context.consent.is_active():
                    return ComplianceDecision(
                        permitted=False,
                        rejection_code="TCPA_EXPRESS_CONSENT_REQUIRED",
                        rejection_reason="TCPA requires prior express consent or existing business relationship for automated service notifications.",
                        applicable_jurisdiction=jurisdiction,
                        resolved_timezone=resolved_tz_name,
                        audit_notes=audit_notes,
                    )

        # All policies satisfied
        return ComplianceDecision(
            permitted=True,
            applicable_jurisdiction=jurisdiction,
            resolved_timezone=resolved_tz_name,
            mandated_calling_window=(9, 21),
            scrubbing_status=context.scrubbing_provenance,
            audit_notes=audit_notes,
        )

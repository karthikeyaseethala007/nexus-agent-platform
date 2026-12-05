"""Unit tests for the telecom regulatory compliance policy evaluation engine."""

from __future__ import annotations

from datetime import datetime
import time
import zoneinfo
import pytest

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


def test_india_promotional_call_must_use_140_series_and_dlt():
    evaluator = TelecomComplianceEvaluator()

    dlt = DLTRegistration(
        entity_id="PE_1001",
        header_id="NEXUSA",
        template_id="DLT_PROMO_01",
        template_category=CallClassification.PROMOTIONAL,
        registered_at=time.time(),
        is_valid=True,
    )
    consent = ConsentRecord(
        consent_id="c_001",
        recipient_number="+919876500000",
        provenance=ConsentProvenance.EXPLICIT_OPT_IN_DIGITAL,
        granted_at=time.time() - 3600,
    )

    kolkata_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    daytime_in = datetime(2026, 11, 22, 14, 0, tzinfo=kolkata_tz)

    # 1. Promotional call using standard Virtual DID is rejected (must use 140-series)
    ctx_invalid_series = ComplianceContext(
        recipient_number="+919876500000",
        tenant_id="tenant_in",
        call_purpose=CallPurpose.MARKETING_PROMOTIONAL,
        classification=CallClassification.PROMOTIONAL,
        numbering_series=NumberingSeries.IN_VIRTUAL_DID,
        sender_id="08045678900",
        consent=consent,
        dlt_registration=dlt,
    )
    decision = evaluator.evaluate(ctx_invalid_series, reference_dt=daytime_in)
    assert decision.permitted is False
    assert decision.rejection_code == "INVALID_PROMOTIONAL_NUMBERING_SERIES"

    # 2. Promotional call with 140-series and valid DLT is permitted
    ctx_valid = ComplianceContext(
        recipient_number="+919876500000",
        tenant_id="tenant_in",
        call_purpose=CallPurpose.MARKETING_PROMOTIONAL,
        classification=CallClassification.PROMOTIONAL,
        numbering_series=NumberingSeries.IN_140_TELEMARKETING,
        sender_id="1409990001",
        consent=consent,
        dlt_registration=dlt,
        scrubbing_provenance=ScrubbingProvenance.LOCAL_CACHE_SIMULATED,
    )
    decision_valid = evaluator.evaluate(ctx_valid, reference_dt=daytime_in)
    assert decision_valid.permitted is True
    assert decision_valid.applicable_jurisdiction == "IN"
    assert decision_valid.scrubbing_status == ScrubbingProvenance.LOCAL_CACHE_SIMULATED


def test_india_promotional_call_blocked_by_ndnc():
    evaluator = TelecomComplianceEvaluator()
    kolkata_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    daytime_in = datetime(2026, 11, 22, 14, 0, tzinfo=kolkata_tz)

    ctx_dnd = ComplianceContext(
        recipient_number="+919876500000",
        tenant_id="tenant_in",
        call_purpose=CallPurpose.MARKETING_PROMOTIONAL,
        classification=CallClassification.PROMOTIONAL,
        numbering_series=NumberingSeries.IN_140_TELEMARKETING,
        sender_id="1409990001",
        is_dnd_registered=True,
        scrubbing_provenance=ScrubbingProvenance.LOCAL_CACHE_SIMULATED,
        consent=ConsentRecord("c1", "+919876500000", ConsentProvenance.EXPLICIT_OPT_IN_DIGITAL, time.time()),
        dlt_registration=DLTRegistration("PE1", "HDR", "DLT1", CallClassification.PROMOTIONAL, time.time()),
    )
    decision = evaluator.evaluate(ctx_dnd, reference_dt=daytime_in)
    assert decision.permitted is False
    assert decision.rejection_code == "TRAI_NDNC_BLOCKED"


def test_us_promotional_call_requires_written_consent():
    evaluator = TelecomComplianceEvaluator()
    la_tz = zoneinfo.ZoneInfo("America/Los_Angeles")
    daytime_la = datetime(2026, 11, 22, 14, 0, tzinfo=la_tz)

    # 1. Digital opt-in insufficient for automated promotional telemarketing under TCPA (written required)
    ctx_digital = ComplianceContext(
        recipient_number="+14155550199",
        tenant_id="tenant_us",
        call_purpose=CallPurpose.MARKETING_PROMOTIONAL,
        classification=CallClassification.PROMOTIONAL,
        numbering_series=NumberingSeries.US_10DLC_LOCAL,
        sender_id="+14155550100",
        consent=ConsentRecord("c_dig", "+14155550199", ConsentProvenance.EXPLICIT_OPT_IN_DIGITAL, time.time()),
    )
    decision_dig = evaluator.evaluate(ctx_digital, reference_dt=daytime_la)
    assert decision_dig.permitted is False
    assert decision_dig.rejection_code == "TCPA_WRITTEN_CONSENT_REQUIRED"

    # 2. Prior Express Written Consent permitted
    ctx_written = ComplianceContext(
        recipient_number="+14155550199",
        tenant_id="tenant_us",
        call_purpose=CallPurpose.MARKETING_PROMOTIONAL,
        classification=CallClassification.PROMOTIONAL,
        numbering_series=NumberingSeries.US_10DLC_LOCAL,
        sender_id="+14155550100",
        consent=ConsentRecord("c_wri", "+14155550199", ConsentProvenance.EXPLICIT_OPT_IN_WRITTEN, time.time()),
    )
    decision_wri = evaluator.evaluate(ctx_written, reference_dt=daytime_la)
    assert decision_wri.permitted is True


def test_opt_out_and_fail_closed_timezone():
    evaluator = TelecomComplianceEvaluator()

    # Opted-out recipient
    ctx_optout = ComplianceContext(
        recipient_number="+14155550199",
        tenant_id="tenant_us",
        call_purpose=CallPurpose.CUSTOMER_SUPPORT,
        classification=CallClassification.TRANSACTIONAL,
        numbering_series=NumberingSeries.US_10DLC_LOCAL,
        sender_id="+14155550100",
        opt_out_requested=True,
    )
    dec_optout = evaluator.evaluate(ctx_optout)
    assert dec_optout.permitted is False
    assert dec_optout.rejection_code == "RECIPIENT_OPTED_OUT"

    # Unresolvable country code (fail closed)
    ctx_unknown = ComplianceContext(
        recipient_number="+99912345678",
        tenant_id="tenant_us",
        call_purpose=CallPurpose.CUSTOMER_SUPPORT,
        classification=CallClassification.TRANSACTIONAL,
        numbering_series=NumberingSeries.GLOBAL_E164,
        sender_id="+14155550100",
    )
    dec_unknown = evaluator.evaluate(ctx_unknown)
    assert dec_unknown.permitted is False
    assert dec_unknown.rejection_code == "UNRESOLVED_TIMEZONE"

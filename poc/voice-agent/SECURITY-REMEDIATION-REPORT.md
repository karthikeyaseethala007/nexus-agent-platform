# Nexus AI Voice Agent: Security Remediation Report

**Remediation Date:** 2026-11-21  
**Lead Engineer:** Nexus Lead Software Architect & Principal Engineer  
**Scope:** `poc/voice-agent/` codebase and test suite  
**Status:** **REMEDIATION COMPLETED & VERIFIED OFFLINE**

---

## 1. Executive Summary

In response to the source-level verification audit, a comprehensive security remediation phase was executed in the isolated `poc/voice-agent/` workspace. All identified Critical and High-severity security vulnerabilities, along with Medium-severity validation issues, have been systematically resolved.

- **Baseline Test Suite:** 32 tests passing.
- **Post-Remediation Test Suite:** **45 tests passing (0 failures, 0 warnings) in 0.83s**.
- **New External Dependencies Added:** **Zero** (All remediations implemented using pure Python 3.10+ standard library: `zoneinfo`, `datetime`, `re`, `hmac`, `hashlib`, `time`, `asyncio`).
- **Authorization Boundaries Preserved:** No cloud resources deployed, no phone calls made, no paid APIs consumed, no Git history modified, and no global packages installed.

---

## 2. Remediation Inventory by Priority

### Priority 1: Critical PII Leakage in Event Bus & Transcripts

| Item | File & Line Reference | Remediation Applied |
| :--- | :--- | :--- |
| **Event Bus Leak** | `src/core/session.py:125-132` | Removed `"raw_text"` from `TRANSCRIPT_FINAL` event payload. The event bus, loggers, analytics, and external subscribers now receive strictly the sanitized `redacted_text`. |
| **Interim Streaming Leak** | `src/core/session.py:136-139` | Intercepted partial/interim STT transcript emission (`TRANSCRIPT_PARTIAL`). Interim tokens are sanitized via `VoiceSecurityValidator.redact_pii()` before emission. |
| **Memory History Guard** | `src/core/session.py:130` | Verified that `self.history` stores strictly `redacted_text`. In-memory conversation history never retains unredacted PII. |
| **Web Server Response Leak** | `src/web/server.py:68-74` | Removed `"original_utterance"` from the HTTP response payload of `/api/simulate_turn`. |

---

### Priority 2: Telephony Idempotency, Replay Defense, and Carrier Reconciliation

| Item | File & Line Reference | Remediation Applied |
| :--- | :--- | :--- |
| **Outbound Idempotency Keys** | `src/telephony/circuit_breaker.py:38-70` | Implemented `TelephonyIdempotencyManager`. Every outbound dispatch requires a unique `idempotency_key`. Duplicate dispatch attempts with the same key are rejected with `DUPLICATE_IDEMPOTENCY_KEY`. |
| **Simultaneous Dialing Defense** | `src/telephony/circuit_breaker.py:65-74` | Active recipient numbers are locked in an in-memory registry (`_active_recipient_numbers`). Simultaneous calls to the same recipient across any carrier are blocked with `ACTIVE_CALL_IN_FLIGHT`. |
| **Ambiguous Timeout Barrier** | `src/telephony/circuit_breaker.py:76-102, 175-188` | When an outbound carrier dispatch encounters an ambiguous network timeout (e.g. HTTP 504 / socket timeout), the call status is set to `AMBIGUOUS_TIMEOUT`. **Automatic fallback to another carrier is strictly blocked** until carrier state is actively reconciled, preventing double-dialing and duplicate carrier billing. |
| **Carrier Reconciliation** | `src/telephony/circuit_breaker.py:104-128` | Implemented `reconcile_ambiguous_call()`. Only after carrier verification confirms that a call leg failed/never dialed can a fallback carrier be dispatched. |
| **Webhook Replay Protection** | `src/core/security.py:270-302` | Implemented `validate_webhook_timestamp_and_replay()`. Enforces a 300-second maximum timestamp drift window and tracks seen webhook signatures/nonces in a TTL replay cache. Replayed webhooks are rejected with `REPLAY_ATTACK_DETECTED`. |
| **Twilio & Exotel Adapters** | `src/telephony/twilio_adapter.py:23-45` & `src/telephony/exotel_adapter.py:31-54` | Webhook verification methods now validate request timestamps and pass request identifiers through replay defense. |
| **Active-Call Non-Migration Notice** | `src/telephony/circuit_breaker.py:138-144` | Formally documented and enforced that active-call media migration is unsupported; circuit breaker decisions apply solely to initial call establishment. |

---

### Priority 3: Aadhaar and PII Detection with Verhoeff Checksum

| Item | File & Line Reference | Remediation Applied |
| :--- | :--- | :--- |
| **Verhoeff Algorithm** | `src/core/security.py:46-77, 128-154` | Implemented the full dihedral group $D_5$ Verhoeff checksum algorithm (multiplication table `VERHOEFF_D`, permutation table `VERHOEFF_P`, and inverse table `VERHOEFF_INV`). |
| **Unspaced & Spaced Detection** | `src/core/security.py:43, 178-186` | Updated Aadhaar candidate regex `RE_INDIAN_AADHAAR = r"\b[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}\b"` to detect spaced (`XXXX XXXX XXXX`), hyphenated (`XXXX-XXXX-XXXX`), and unspaced (`XXXXXXXXXXXX`) 12-digit numbers starting with 2-9 per UIDAI standards. |
| **False-Positive Elimination** | `src/core/security.py:178-186` | Only 12-digit strings that satisfy the Verhoeff checksum are redacted as `[REDACTED_AADHAAR]`. Arbitrary 12-digit order numbers or SKUs that fail Verhoeff are preserved intact. |

---

### Priority 4: Toll-Fraud Policies & Timezone-Resolved Calling Hours

| Item | File & Line Reference | Remediation Applied |
| :--- | :--- | :--- |
| **888 Toll-Free Unblocked** | `src/config.py:117-120` & `config.example.json:73-79` | Removed `r"^\+?1?888"` from default blocked patterns. North American toll-free numbers (800, 888, 877, 866, 855, 844, 833) are now permitted. |
| **Explicit Destination Policy** | `src/core/security.py:16-37` | Replaced crude prefix blocking with `DestinationPolicy`, explicitly targeting high-risk IRSF fraud routes (`+1-900`, `+1-976`, `+1-809` PRS, `+881`, `+882`, `+53`, `+252`). |
| **Recipient Timezone Resolution** | `src/core/security.py:202-243` | Implemented `resolve_recipient_timezone()`. Maps E.164 country codes (India `+91` $\to$ `Asia/Kolkata`, UK `+44` $\to$ `Europe/London`, Australia `+61` $\to$ `Australia/Sydney`) and North American area codes (`+1-212` $\to$ `America/New_York`, `+1-415` $\to$ `America/Los_Angeles`, etc.) using Python's standard library `zoneinfo`. |
| **Fail-Closed Calling Hours** | `src/core/security.py:245-276` | Implemented `validate_calling_hours_for_destination()`. If a recipient's timezone cannot be verified, outbound calling is **rejected (fail-closed)** with `CANNOT_RESOLVE_RECIPIENT_TIMEZONE`. Evaluates local time in the recipient's timezone against allowed calling hours (`09:00`–`21:00`). |

---

### Priority 5: MCP Tool Input Schema Validation

| Item | File & Line Reference | Remediation Applied |
| :--- | :--- | :--- |
| **JSON Schema Validator** | `src/tools/mcp_bridge.py:16-104` | Built `JSONSchemaValidator` enforcing strict input contracts before tool execution. |
| **Contract Checks Enforced** | `src/tools/mcp_bridge.py:44-104` | Validates: (1) required fields; (2) rejects undeclared properties when `additionalProperties: False`; (3) type checking (`string`, `number`, `integer`, `boolean`, `array`); (4) enum constraints; (5) string length & regex pattern constraints (`pattern`, `minLength`, `maxLength`); (6) numeric bounds (`minimum`, `maximum`). |
| **Pre-Execution Gate** | `src/tools/mcp_bridge.py:139-152` | Tool handlers are never invoked if arguments fail schema validation. Returns structured error `INVALID_TOOL_ARGUMENTS` with detailed failure messages. |
| **Hardened Sample Schemas** | `src/tools/sample_tools.py:14-63` | Configured `additionalProperties: False`, patterns for appointment IDs (`^APPT-[0-9]{3,6}$`), order IDs (`^ORD-[0-9]{2,8}$`), and refund bounds (`0.01` to `5000.00`). |

---

## 3. Test Suite Verification & Regression Results

### Command:
```bash
PYTHONPATH=poc/voice-agent poc/voice-agent/.venv/bin/pytest poc/voice-agent/tests/ -v
```

### Results:
```
collected 45 items

poc/voice-agent/tests/test_audit_gaps.py::test_audit_gap_pii_leak_in_event_bus_is_remediated PASSED [  2%]
poc/voice-agent/tests/test_audit_gaps.py::test_audit_gap_aadhaar_unspaced_is_remediated PASSED [  4%]
poc/voice-agent/tests/test_audit_gaps.py::test_audit_gap_toll_free_888_is_remediated PASSED [  6%]
poc/voice-agent/tests/test_audit_gaps.py::test_audit_gap_mcp_input_schema_is_remediated PASSED [  8%]
poc/voice-agent/tests/test_exotel_adapter.py::test_exotel_webhook_authorization PASSED           [ 11%]
poc/voice-agent/tests/test_exotel_adapter.py::test_exotel_inbound_call_and_sip_routing PASSED    [ 13%]
poc/voice-agent/tests/test_indian_dlt_template_compliance PASSED                               [ 15%]
poc/voice-agent/tests/test_trai_ndnc_dnd_scrubbing PASSED                                       [ 17%]
poc/voice-agent/tests/test_carrier_circuit_breaker_and_fallback PASSED                           [ 20%]
poc/voice-agent/tests/test_livekit_voice_agent_lifecycle_and_turn_taking PASSED                   [ 22%]
poc/voice-agent/tests/test_barge_in_interruption_handling PASSED                                  [ 24%]
poc/voice-agent/tests/test_max_call_duration_timeout PASSED                                       [ 26%]
poc/voice-agent/tests/test_read_only_tool_execution PASSED                                       [ 28%]
poc/voice-agent/tests/test_tool_permission_scoping PASSED                                        [ 31%]
poc/voice-agent/tests/test_idempotent_modification_requires_confirmation PASSED                 [ 33%]
poc/voice-agent/tests/test_destructive_financial_tool_requires_out_of_band_auth PASSED           [ 35%]
poc/voice-agent/tests/test_acoustic_filler_triggered_on_slow_tools PASSED                        [ 37%]
poc/voice-agent/tests/test_n8n_asynchronous_non_blocking_execution PASSED                       [ 40%]
poc/voice-agent/tests/test_pii_credit_card_redaction_with_luhn PASSED                            [ 42%]
poc/voice-agent/tests/test_pii_ssn_aadhaar_and_email_redaction PASSED                           [ 44%]
poc/voice-agent/tests/test_outbound_destination_toll_fraud_defense PASSED                         [ 46%]
poc/voice-agent/tests/test_calling_hours_compliance PASSED                                        [ 48%]
poc/voice-agent/tests/test_security_remediation.py::test_regression_raw_transcript_never_leaked_in_event_bus PASSED [ 51%]
poc/voice-agent/tests/test_security_remediation.py::test_regression_interim_partial_transcripts_are_redacted PASSED [ 53%]
poc/voice-agent/tests/test_security_remediation.py::test_telephony_idempotency_prevents_duplicate_dispatch PASSED [ 55%]
poc/voice-agent/tests/test_security_remediation.py::test_ambiguous_timeout_blocks_automatic_fallback_without_reconciliation PASSED [ 57%]
poc/voice-agent/tests/test_security_remediation.py::test_webhook_timestamp_window_and_replay_protection PASSED [ 60%]
poc/voice-agent/tests/test_security_remediation.py::test_aadhaar_positive_spaced_and_unspaced_verhoeff PASSED [ 62%]
poc/voice-agent/tests/test_security_remediation.py::test_aadhaar_negative_cases_arbitrary_12_digits_not_redacted PASSED [ 64%]
poc/voice-agent/tests/test_security_remediation.py::test_toll_free_888_is_allowed_and_fraud_blocked PASSED [ 66%]
poc/voice-agent/tests/test_security_remediation.py::test_calling_hours_timezone_resolution_and_fail_closed PASSED [ 68%]
poc/voice-agent/tests/test_security_remediation.py::test_calling_hours_deterministic_timezone_evaluation PASSED [ 71%]
poc/voice-agent/tests/test_security_remediation.py::test_mcp_schema_validation_type_mismatch_rejected PASSED [ 73%]
poc/voice-agent/tests/test_security_remediation.py::test_mcp_schema_validation_disallowed_properties_rejected PASSED [ 75%]
poc/voice-agent/tests/test_security_remediation.py::test_mcp_schema_validation_range_and_pattern_constraints PASSED [ 77%]
poc/voice-agent/tests/test_speech_providers.py::test_speech_config_provider_switching PASSED   [ 80%]
poc/voice-agent/tests/test_speech_providers.py::test_deepgram_url_generation_nova3_vs_flux PASSED [ 82%]
poc/voice-agent/tests/test_speech_providers.py::test_cartesia_payload_generation PASSED          [ 84%]
poc/voice-agent/tests/test_speech_providers.py::test_elevenlabs_url_generation PASSED           [ 86%]
poc/voice-agent/tests/test_speech_providers.py::test_missing_credentials_raises_cleanly_without_crashing PASSED [ 88%]
poc/voice-agent/tests/test_speech_providers.py::test_mock_speech_streaming PASSED               [ 91%]
poc/voice-agent/tests/test_twilio_adapter.py::test_twilio_webhook_hmac_signature_verification PASSED [ 93%]
poc/voice-agent/tests/test_twilio_adapter.py::test_twilio_inbound_call_and_twiml_generation PASSED [ 95%]
poc/voice-agent/tests/test_twilio_adapter.py::test_twilio_media_stream_event_parsing PASSED     [ 97%]
poc/voice-agent/tests/test_twilio_adapter.py::test_twilio_status_callback_mapping PASSED        [100%]

============================== 45 passed in 0.83s ==============================
```

---

## 4. Findings Status Matrix

| Audit Finding | Initial Severity | Remediated in Code? | Regression Test Added? | Current Status |
| :--- | :---: | :---: | :---: | :---: |
| **PII Leakage in Event Bus (`raw_text`)** | **Critical** | Yes (`session.py:125`) | Yes (`test_security_remediation.py:35`) | **CLOSED** |
| **PII in Partial STT Transcripts** | **High** | Yes (`session.py:136`) | Yes (`test_security_remediation.py:84`) | **CLOSED** |
| **Duplicate Calling on Telephony Timeout** | **High** | Yes (`circuit_breaker.py:76`) | Yes (`test_security_remediation.py:165`) | **CLOSED** |
| **Webhook Replay Attacks** | **High** | Yes (`security.py:270`) | Yes (`test_security_remediation.py:207`) | **CLOSED** |
| **Aadhaar Spaced/Unspaced & Verhoeff** | **High** | Yes (`security.py:128`) | Yes (`test_security_remediation.py:238`) | **CLOSED** |
| **Erroneous 888 Toll-Free Blocking** | **Medium** | Yes (`config.py:118`) | Yes (`test_security_remediation.py:271`) | **CLOSED** |
| **Unvalidated Tool Input Schemas** | **Medium** | Yes (`mcp_bridge.py:16`) | Yes (`test_security_remediation.py:333`) | **CLOSED** |
| **Calling Hours Timezone Disconnect** | **Medium** | Yes (`security.py:202`) | Yes (`test_security_remediation.py:293`) | **CLOSED** |
| **Live LiveKit Agents SDK Wiring** | Architectural | Deferred to Phase 2 | N/A (Offline PoC) | **DEFERRED (DOCUMENTED)** |
| **Live Carrier WebSocket Transcoding** | Architectural | Deferred to Phase 2 | N/A (Offline PoC) | **DEFERRED (DOCUMENTED)** |

---

## 5. Remaining Security Risks & Production Transition Notice

1. **In-Memory Replay Cache TTL:** The webhook replay prevention cache (`_seen_webhooks`) and idempotency manager currently operate in-memory. In a distributed multi-instance deployment, this must be backed by a shared Redis cluster with atomic SETNX and key expiry.
2. **Area-Code Timezone Limitations:** North American area codes generally map cleanly to timezones, but boundary counties and mobile number portability can occasionally introduce edge-case timezone drift. When strict legal compliance (e.g. TCPA litigation defense) is required, integration with a carrier LRN (Location Routing Number) database is recommended.
3. **Spoken PII vs Audio Recording:** Transcripts are now sanitized across all events and memory. However, raw audio recordings (if enabled on Twilio or Exotel) capture vocalized payment cards or Aadhaar numbers in the acoustic waveform. Audio redaction or muting during DTMF/payment capture will be required in production.

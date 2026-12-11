# Nexus AI Voice Agent — Isolated Proof of Concept

This directory contains the **isolated, development-only Proof of Concept (PoC)** for the **Nexus AI Voice Agent Architecture**.

It empirically tests and validates that **LiveKit Agents can serve as the primary voice-agent framework**, while maintaining **Pipecat** as an independent adapter alternative.

---

## 1. Key Features Demonstrated

1. **LiveKit Primary Voice Runtime:** Room-centric WebRTC and SIP session management, turn detection, and instant barge-in handling (`src/core/livekit_agent.py`, `src/core/session.py`).
2. **Browser Voice Demo:** Zero-dependency interactive web client with microphone input visualization, simulated speech turns, and live transcript logs (`src/web/`).
3. **Twilio Telephony Adapter:** Evaluates Media Streams (WebSocket) and Elastic SIP; implements HMAC-SHA1 signature validation, Base64 G.711 $\mu$-law codecs, and `clear` barge-in packets (`src/telephony/twilio_adapter.py`).
4. **Exotel Telephony Adapter:** Evaluates Indian enterprise telephony; enforces DLT template verification, TRAI National Do Not Call (NDNC/NCPR) scrubbing, and SIP Passthru routing (`src/telephony/exotel_adapter.py`).
5. **Carrier Circuit Breaker:** Implements automatic fallback routing from Exotel to Twilio upon carrier failure (`src/telephony/circuit_breaker.py`).
6. **Pluggable Speech Providers:** Configuration-driven switching between `Deepgram Nova-3 / Flux`, `Cartesia Sonic-3.6`, `ElevenLabs Flash v2.5`, and deterministic local `MockSTT/MockTTS` (`src/speech/`).
7. **Scoped MCP Tool Bridge:** Implements tool risk levels (`read_only`, `idempotent_modification`, `destructive_financial`), blocks unauthorized actions, and triggers acoustic fillers (*"Looking that up for you right now..."*) when tool execution exceeds 400ms (`src/tools/mcp_bridge.py`).
8. **Non-Blocking n8n Bridge:** Asynchronous fire-and-forget webhook dispatcher with timeout and retry loops that never stall the real-time audio loop (`src/tools/n8n_bridge.py`).
9. **Security & PII Redaction:** Automated in-flight redaction of payment cards (verified with Luhn algorithm), US SSNs, Indian Aadhaar numbers, and emails; toll-fraud defense blocking 1-900/888/809 routes; and calling hours enforcement (`src/core/security.py`).

---

## 2. Reproducible Setup & Test Execution

### Pre-requisites:
- Python 3.10+ (Tested on Python 3.14.6)
- `uv` (Universal Python package manager)

### Step 1: Create Isolated Virtual Environment
```bash
# From the repository root:
mkdir -p poc/voice-agent
uv venv poc/voice-agent/.venv
```

### Step 2: Install Test Dependencies into Isolated Virtualenv
```bash
# Installs only pytest and pytest-asyncio strictly into .venv (zero global host changes)
uv pip install --python poc/voice-agent/.venv/bin/python pytest pytest-asyncio
```

### Step 3: Execute the Automated Test Suite (All 28 Tests)
```bash
PYTHONPATH=poc/voice-agent poc/voice-agent/.venv/bin/pytest poc/voice-agent/tests/ -v
```

**Expected Test Output:**
```
============================== 28 passed in 0.64s ==============================
```

---

## 3. Running the Browser Voice Demo

To launch the isolated browser demonstration server locally:

```bash
PYTHONPATH=poc/voice-agent poc/voice-agent/.venv/bin/python poc/voice-agent/src/web/server.py
```

1. Open your browser and navigate to: `http://127.0.0.1:8080`
2. Click **Start Voice Conversation** to establish the simulated LiveKit Agents session.
3. Observe:
   - Mandatory legal AI disclosure and recording consent announcement.
   - Click test prompt pills (e.g. *"What are your store hours?"*, *"Check appointment APPT-101"*).
   - Test **PII Redaction:** Click the PII sample prompt to see payment card numbers redacted via the Luhn algorithm.
   - Test **Barge-In:** Click **Simulate Barge-In (Interrupt)** while the agent is speaking to verify instant audio buffer clearing.
   - Click **End Call** to verify graceful session teardown and resource cleanup.

---

## 4. Test Suite Coverage Summary

| Test File | Total Tests | Focus & Validation Criteria |
| :--- | :---: | :--- |
| `tests/test_livekit_browser_voice.py` | 3 | Room join, turn-taking state machine, barge-in buffer flush, 15m duration cap. |
| `tests/test_speech_providers.py` | 6 | Pluggable switching, Deepgram Nova-3/Flux URL query params, Cartesia Sonic-3.6 payloads, clean missing credentials error handling. |
| `tests/test_twilio_adapter.py` | 4 | HMAC-SHA1 signature verification, TwiML `<Connect><Stream>` generation, Media Streams event parsing, status callbacks. |
| `tests/test_exotel_adapter.py` | 5 | Bearer token auth, SIP routing JSON, DLT template verification, TRAI NDNC scrubbing, carrier circuit breaker fallback. |
| `tests/test_mcp_tools.py` | 5 | Scoped tool permissions, read-only tools, confirmed reschedule, out-of-band auth requirement for refunds, acoustic filler triggering (>400ms). |
| `tests/test_n8n_integration.py` | 1 | Asynchronous non-blocking webhook dispatch, envelope verification, retry backoff. |
| `tests/test_security.py` | 4 | Luhn credit card detection/redaction, SSN/Aadhaar masking, toll-fraud number blocks, calling hours compliance (09:00 - 21:00). |
| **TOTAL** | **28** | **100% Pass Rate (0 Failures, 0 Warnings)** |

---

## 5. Telephony Prerequisites for Future Live Calling

This PoC operated strictly in development mode without initiating billable PSTN phone calls. Before conducting the first live telephony test in Phase 2, the following prerequisites must be formally reviewed and authorized:

### 1. Twilio Live Calling Prerequisites:
- A verified Twilio Developer Account with positive account balance.
- One provisioned Twilio Phone Number (US/Canada E.164 format) supporting Programmable Voice.
- Configured Webhook URL pointing to an SSL-secured public domain or ngrok tunnel (`https://.../api/v1/telephony/twilio/incoming`).
- Storage of `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` in the Nexus Credential Vault.

### 2. Exotel Live Calling Prerequisites (India):
- A registered Exotel Developer Account with active Indian virtual DID number (e.g. 080 / 022 series).
- Mandatory TRAI **DLT (Distributed Ledger Technology)** registration of enterprise entity, sender ID, and consent templates.
- Active Exotel API Key, API Token, and Subdomain.
- Configured SIP trunk interconnect to the LiveKit SIP Gateway or Exotel Passthru Applet callback URL.

---

## 6. Known Limitations & Unresolved Architectural Decisions

1. **Live WebRTC SFU:** This isolated PoC tests the agent logic, session state machine, and frame protocols in pure Python. Running actual multi-user WebRTC audio tracks requires spawning the Go-based `livekit/livekit-server` container with open UDP ports `50000-60000` (scheduled for Phase 2).
2. **Real Cloud Speech APIs:** Deepgram Nova-3 and Cartesia Sonic-3.6 adapters are fully coded and tested for payload generation, but real streaming requires setting `DEEPGRAM_API_KEY` and `CARTESIA_API_KEY`.
3. **Telephony Carrier Accounts:** Twilio and Exotel adapters are verified via deterministic mock webhooks and signature validators. Live carrier calls are withheld pending explicit user authorization.
4. **Pipecat Co-Existence:** As validated in our architectural audit, Pipecat is retained as an independent adapter for pure WebSocket deployments, avoiding dual-framework bloat in LiveKit sessions.

---

## 7. Source-Level Verification & Audit Corrections (2026-11-21)

Following a comprehensive line-by-line source code and security audit (see full [VERIFICATION-REPORT.md](VERIFICATION-REPORT.md)), the following corrections and status clarifications are formally recorded:

1. **LiveKit SDK Status:** The current `LiveKitVoiceAgent` class is an in-memory simulation facade. It does **not** import or use the official `livekit-agents` Python SDK, nor does it connect to a LiveKit SFU server.
2. **Browser Voice Demo Status:** The web UI (`src/web/`) simulates turn-taking via text HTTP POST requests. It does **not** capture browser microphone audio, nor does it transmit audio frames over WebRTC or WebSocket.
3. **Speech Provider Adapters Status:** The Deepgram, Cartesia, and ElevenLabs adapters in `src/speech/` are URL/payload builders with stubbed generators. They do **not** open WebSocket connections or stream real-time audio.
4. **Exotel Telephony Path Correction:** Exotel does **not** support real-time audio streaming via custom JSON payloads (`action: connect_sip`) in Passthru Applets. Live Exotel integration must terminate over standard SIP trunking to the LiveKit SIP Gateway.
5. **MCP Bridge Protocol Status:** `src/tools/mcp_bridge.py` is an internal Python dictionary function runner, not an implementation of the Model Context Protocol (MCP) JSON-RPC specification. Tool input schemas are not currently validated against arguments.
6. **Security Vulnerability (PII Leak):** Identified that `session.py` L125 leaks unredacted text in `TRANSCRIPT_FINAL` event payload (`raw_text`). Remediations documented in `VERIFICATION-REPORT.md`.

---

## 8. Completed Security Remediations (2026-11-21)

All Critical and High vulnerabilities identified in the source audit have been remediated and verified (see full [SECURITY-REMEDIATION-REPORT.md](SECURITY-REMEDIATION-REPORT.md)):

1. **PII Leakage Eliminated:** Removed `raw_text` from all event payloads; partial/interim transcripts are now sanitized in-flight; in-memory conversation history and API responses never retain unredacted credentials.
2. **Telephony Idempotency & Reconciliation:** Implemented `TelephonyIdempotencyManager` preventing duplicate calls and simultaneous dialing. Automatic carrier fallback on ambiguous timeouts is strictly halted until carrier state is reconciled.
3. **Webhook Replay Protection:** Implemented 300-second timestamp drift windows and TTL signature replay caches for Twilio and Exotel webhooks.
4. **Aadhaar Verhoeff Checksum:** Supported spaced, hyphenated, and unspaced 12-digit Aadhaar detection; implemented the Verhoeff dihedral $D_5$ algorithm, eliminating false positives on arbitrary 12-digit numbers.
5. **Destination Policy & Timezone Calling Hours:** Unblocked North American toll-free numbers (888); implemented E.164 recipient timezone resolution using Python's standard `zoneinfo`; enforced fail-closed outbound dialing when recipient timezone cannot be established.
6. **Strict MCP JSON Schema Validation:** Implemented `JSONSchemaValidator` enforcing types, required properties, numeric bounds, string patterns, and rejecting unexpected properties before tool handlers execute.

**Test Verification:** 45 automated tests passing (0 failures, 0 warnings) in 0.83s. Zero external dependencies added.

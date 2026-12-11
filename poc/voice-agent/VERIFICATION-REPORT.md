# Nexus AI Voice Agent PoC: Source-Level Verification and Integration Readiness Audit

**Audit Date:** 2026-11-21  
**Auditor:** Nexus Lead Software Architect & Principal Engineer  
**Scope:** `poc/voice-agent/` codebase, tests, specifications, and claims made in initial evaluation reports.  
**Mode:** Offline, isolated, non-destructive audit.

---

## Executive Summary & Go / No-Go Recommendation

### Verdict: **NO-GO FOR PRODUCTION OR LIVE CARRIER TELEPHONY**
### Readiness Status: **PRE-ALPHA ARCHITECTURAL PROTOTYPE ONLY**

The current implementation in `poc/voice-agent/` provides valuable architectural models and verified protocol generators (such as Twilio Media Streams framing and HMAC validation). However, a rigorous line-by-line source code audit reveals that **none of the real-time media, speech streaming, WebRTC, or carrier network layers are actually functional**. 

The initial evaluation report overstated the readiness of the system by describing simulated facades and protocol payload generators as working integrations. Specifically:
- The **LiveKit Agents SDK is not imported, installed, or integrated**. The runtime is a pure Python in-memory simulation.
- The **browser voice demo captures zero audio**. It sends text strings over HTTP POST and animates a synthetic sine wave canvas.
- The **speech provider adapters (Deepgram, Cartesia, ElevenLabs) are URL and JSON payload builders with empty streaming stubs**. No WebSockets are connected.
- The **Exotel integration relies on an unsupported, fictional JSON response format** (`"action": "connect_sip"`), which Exotel's Passthru Applet cannot process for bidirectional audio.
- The **MCP bridge is an internal Python dictionary function dispatcher**, completely omitting the JSON-RPC 2.0 Model Context Protocol specification and input schema validation.
- A **critical PII data leak exists in the session event bus**, where unredacted credit card and personal numbers are placed in event payloads despite passing transcript redaction.

Before any live browser audio, Twilio, or Exotel trials can occur, substantial foundational re-engineering is required.

---

## 1. Verified Real Implementations

The following components contain real, mechanically functional logic that operates correctly without simulation:

1. **Twilio Webhook HMAC-SHA1 Signature Validator** (`src/telephony/twilio_adapter.py` & `src/core/security.py` L85-106):
   - Correctly sorts POST parameters lexicographically, appends them to the target URL, computes the HMAC-SHA1 digest using the auth token, Base64 encodes the result, and compares with constant-time equality (`hmac.compare_digest`).
2. **Twilio Media Streams Protocol Encoders & Decoders** (`src/telephony/twilio_adapter.py` L82-135):
   - Correctly constructs TwiML `<Connect><Stream>` XML elements.
   - Accurately decodes inbound Base64-encoded G.711 $\mu$-law audio packets into raw bytes.
   - Formats outbound audio frames into valid Twilio Media Streams JSON packets (`"event": "media"`).
   - Generates the standard Twilio `"event": "clear"` JSON control frame for flushing carrier-side playback buffers upon interruption.
3. **Credit Card Luhn Checksum Algorithm** (`src/core/security.py` L23-36):
   - Correct mathematical implementation of the Luhn mod-10 algorithm. Accurately distinguishes valid payment card numbers (e.g. Visa/Mastercard test sequences) from arbitrary 16-digit serial numbers.
4. **Deterministic Mock Speech Engines** (`src/speech/mock_speech.py`):
   - Functioning in-memory asynchronous generators yielding `STTResult` and synthetic 16-bit mono PCM chunks (`MockTTS`) with interruption state flags.
5. **Circuit Breaker State Machine** (`src/telephony/circuit_breaker.py`):
   - Fully functional 3-state finite state machine (`CLOSED`, `OPEN`, `HALF_OPEN`) tracking failure counts and recovery timeouts for initial route selection.
6. **Acoustic Filler Delay Trigger** (`src/tools/mcp_bridge.py` L81-94):
   - Correctly schedules an asynchronous timer task that fires a conversational filler phrase callback when tool execution exceeds a configurable threshold (e.g., 400ms).

---

## 2. Mock-Only Implementations

The following components were presented as functional subsystems, but upon source inspection, are strictly mock objects or local simulations:

1. **LiveKit Voice Agent Runtime** (`src/core/livekit_agent.py`):
   - Does **not** import `livekit` or `livekit.agents`.
   - Does **not** use `JobContext`, `JobProcess`, `WorkerOptions`, `rtc.Room`, `rtc.AudioTrack`, or `agents.VoiceAssistant`.
   - `connect_and_start()` simply sets an internal boolean `self.is_connected = True` and calls an internal session method. It never establishes WebRTC signaling, ICE candidate exchanges, or room connection.
   - `simulate_user_utterance()` bypasses all audio ingestion and directly injects text into the conversation history.
2. **Browser Voice Client & Demo** (`src/web/static/app.js`, `src/web/server.py`):
   - **Zero microphone capture**: There is no `navigator.mediaDevices.getUserMedia()` call in the client code.
   - **Zero audio transport**: Clicking prompt pills sends an HTTP POST with `{ utterance: prompt }` text to `/api/simulate_turn`.
   - **Zero speech processing**: `server.py` performs basic substring matching (`"hour" in user_lower`) and returns a static JSON string response.
   - **Synthetic Visualizer**: The canvas waveform is drawn using a periodic JavaScript `Math.sin()` function, not an AudioContext AnalyserNode reading microphone input.
3. **Turn Detection and VAD** (`src/core/session.py` L95-111):
   - There is no Silero VAD, WebRTC VAD, or acoustic energy model.
   - Transitions between speaking and listening are triggered by test scripts or manual HTTP endpoints calling `handle_user_speech_start()`.
4. **TRAI NDNC Scrubbing & DLT Registry** (`src/telephony/exotel_adapter.py` L22-26, L81-92):
   - DLT template IDs and DND phone numbers are hardcoded Python sets (`_dnd_registry`, `_registered_dlt_templates`). No telecom blockchain API or TRAI scrubbing gateway is contacted.
5. **n8n Workflow Execution** (`src/tools/n8n_bridge.py` L70-82):
   - Defaults to `mock_mode = True`, which sleeps for 50ms and synthesizes a fake execution ID `exec-...`. It was never executed against a live n8n instance.

---

## 3. Incomplete Implementations

The following components contain partial scaffolding, parameter builders, or stubbed methods that cannot perform their intended end-to-end function:

1. **Cloud Speech Adapters (Deepgram, Cartesia, ElevenLabs)** (`src/speech/`):
   - **Deepgram** (`deepgram_stt.py` L68-80): Builds query parameter URLs (`wss://api.deepgram.com/...`), but `push_audio()` contains only a code comment (`# In real live connection: websocket.send(chunk)`). `stream_results()` reads from an `asyncio.Queue` that is never populated by network frames. No WebSocket client (`websockets` or `aiohttp`) exists.
   - **Cartesia** (`cartesia_tts.py` L58-63): `build_payload()` constructs a JSON dictionary, but `synthesize_stream()` is an empty generator that returns immediately without opening a socket.
   - **ElevenLabs** (`elevenlabs_tts.py` L43-47): Generates a WebSocket URL, but contains an empty generator stub with no implementation of ElevenLabs' streaming protocol (BOS configuration packet, text chunk framing, EOS token).
2. **Exotel Telephony Integration** (`src/telephony/exotel_adapter.py` L55-65):
   - Generates an inbound response JSON containing:
     ```json
     {
       "status": "success",
       "action": "connect_sip",
       "sip_target": "sip:tenant-id@sip.nexus-agent.internal:5060",
       "stream_audio_url": "wss://..."
     }
     ```
   - **Architectural Reality**: Exotel's Passthru Applet does **not** interpret or execute this custom JSON format. Exotel Passthru applets expect HTTP redirect codes, plain text/XML applet flow control, or direct SIP URI forwarding configured inside the Exotel Applet Flow Builder. Furthermore, Exotel does not provide a bidirectional WebSocket audio stream feature comparable to Twilio Media Streams. Real-time audio with Exotel must terminate over standard SIP trunking (e.g. FreeSWITCH / LiveKit SIP Gateway).
3. **MCP Tool Bridge** (`src/tools/mcp_bridge.py`):
   - Does **not** implement the Model Context Protocol (MCP) JSON-RPC 2.0 specification over stdio or SSE.
   - Is an internal Python dictionary dispatcher wrapping `sample_tools.py`.
   - **No Schema Validation**: Manifests declare JSON Schemas (`type`, `properties`, `required`), but `execute_tool()` passes arguments directly to handlers (`handler(**arguments)`) without schema verification.
4. **Telephony Codec Handling** (`src/telephony/twilio_adapter.py` L95-103):
   - Decodes Base64 into raw G.711 $\mu$-law bytes (8kHz mono), but provides no resampling or transcoding to linear PCM (16kHz or 24kHz) required by modern ASR and TTS engines.

---

## 4. Incorrect or Misleading Claims in the Original Report

| Component / Feature | Claim in Original PoC Report | Source Code Reality | Severity |
| :--- | :--- | :--- | :--- |
| **LiveKit Integration** | *"LiveKit Agents voice runtime implementation linking WebRTC/SIP rooms to VoiceSession"* | Official `livekit-agents` SDK is not installed or imported. The class is a custom Python facade wrapping an in-memory session. | **Critical** |
| **Browser Voice Demo** | *"Interactive browser voice demo with visualizer canvas, state pills, and turn simulation"* | No microphone audio is captured; no WebRTC or WebSocket audio is transmitted; visualizer is a synthetic sine wave; turns are simulated by HTTP POST of text strings. | **High** |
| **Speech Providers** | *"Pluggable speech providers supporting Deepgram Nova-3/Flux, Cartesia Sonic-3.6, and ElevenLabs Flash v2.5"* | Providers are URL and JSON payload builders only. No WebSocket connections or streaming implementations exist. | **High** |
| **Exotel SIP Routing** | *"Exotel Passthru JSON generator routing call to LiveKit SIP Gateway"* | Exotel does not support this custom JSON action. The generated payload cannot establish a media session on Exotel. | **High** |
| **MCP Integration** | *"Scoped MCP Tool Execution Bridge with permission validation"* | Implements an internal Python function map, not the Model Context Protocol specification. Does not validate input schemas. | **Medium** |
| **Carrier Failover** | *"Automatic carrier fallback routing from Exotel to Twilio"* | Only applies to new call setup routing. Cannot fail over an active, connected call mid-conversation. Retrying failed setup calls risks duplicate calls/billing without deduplication keys. | **Medium** |

---

## 5. SDK and Dependency Inventory

Inspection of `poc/voice-agent/.venv` and environment metadata reveals the exact runtime footprint:

- **Host Environment:** macOS ARM64 (Darwin 24.6.0)
- **Python Version:** 3.14.6
- **Installed Packages:**
  - `pytest == 9.2.0`
  - `pytest-asyncio == 1.5.0`
  - `pluggy == 1.7.0`
  - `iniconfig == 2.1.0`
  - `packaging == 26.0`
- **Missing Core Libraries (Not Installed):**
  - `livekit` / `livekit-agents` (None)
  - `websockets` or `aiohttp` (None - relies solely on stdlib `urllib` and `http.server`)
  - `mcp` (None)
  - `audioop` / `scipy` / `numpy` (None - no audio resampling or codec conversion)

---

## 6. Security & Compliance Findings

```
[CRITICAL] PII Exposure in Event Bus
  Location: poc/voice-agent/src/core/session.py:125-130
  Issue: The VoiceSession redacts PII for transcript display, but explicitly places the unredacted
         raw string in the TRANSCRIPT_FINAL event payload:
         "raw_text": result.text
  Impact: Any listener attached to on_event (loggers, analytics pipelines, monitoring webhooks)
          receives unredacted credit cards, SSNs, and Aadhaar numbers.

[HIGH] Duplicate Call / Billing Race Condition on Telephony Fallback
  Location: poc/voice-agent/src/telephony/circuit_breaker.py:52-57
  Issue: If an outbound call API call to Exotel times out due to network latency, the circuit
         breaker can route the request to Twilio. If Exotel actually initiated dialing before the
         timeout, the platform will dial the customer simultaneously on both carriers, causing
         customer harassment and double billing.
  Remediation: Implement distributed idempotency keys and active call state verification.

[HIGH] Webhook Replay Attacks (Twilio & Exotel)
  Location: poc/voice-agent/src/core/security.py:85-118
  Issue: Webhook validation verifies signatures/tokens but does not inspect request timestamps,
         nonces, or replay windows. An attacker intercepting a valid signed Twilio or Exotel
         payload can replay it indefinitely to trigger duplicate sessions or spoof calls.

[HIGH] Flawed Aadhaar Redaction Regex & Missing Verhoeff Validation
  Location: poc/voice-agent/src/core/security.py:18, 57-60
  Issue: The regex RE_INDIAN_AADHAAR = r"\b\d{4}\s\d{4}\s\d{4}\b" only matches numbers with single
         space separators. Unspaced 12-digit Aadhaar numbers (e.g. 987654321098) or hyphenated
         numbers completely evade redaction. Furthermore, arbitrary 12-digit numbers with spaces
         are falsely flagged because the Verhoeff checksum algorithm is not implemented.

[MEDIUM] Erroneous Toll-Free Destination Blocking
  Location: poc/voice-agent/src/config.py:118 & poc/voice-agent/src/core/security.py:73-77
  Issue: The blocked pattern list includes r"^\+?1?888". In the North American Numbering Plan (NANP),
         888 is an official toll-free code (along with 800, 877, 866, 855, 844, 833). Legitimate
         customer support calls to toll-free numbers are falsely rejected as toll fraud.

[MEDIUM] Unvalidated Tool Input Schema Execution
  Location: poc/voice-agent/src/tools/mcp_bridge.py:96-101
  Issue: Tool arguments are passed directly to Python callables without validating their types,
         ranges, or required properties against input_schema. Malformed inputs cause unhandled
         exceptions inside handlers.

[MEDIUM] Missing Recipient Timezone in Calling Hours Enforcement
  Location: poc/voice-agent/src/core/security.py:80-82
  Issue: validate_calling_hours(local_hour=...) evaluates against an unvalidated integer parameter.
         In production, evaluating calling hours against server time (e.g. UTC or US server time)
         violates TCPA or TRAI regulations when calling customers in different time zones.
         Phone numbers must be mapped to recipient timezones before checking permissible hours.

[LOW] Unused Compiled Regex
  Location: poc/voice-agent/src/core/security.py:20
  Issue: RE_PHONE is compiled at class initialization but is never referenced in redact_pii(),
         leaving telephone numbers unredacted in all transcripts.
```

---

## 7. Required Changes Before a Real Browser Voice Test

1. **Install LiveKit Agents & WebRTC Dependencies:**
   - Add `livekit` and `livekit-agents` to the project virtual environment.
2. **Deploy LiveKit SFU Server:**
   - Deploy `livekit/livekit-server` (e.g., via Docker) locally or on a dev host with signaling (`7880/tcp`) and WebRTC media ports (`50000-60000/udp`).
3. **Rewrite `livekit_agent.py` Using Official SDK:**
   - Implement `WorkerOptions`, `JobContext`, and entrypoint function with `@agents.job`.
   - Bind audio input and output to `rtc.AudioStream` and `rtc.AudioSource`.
4. **Implement Real Browser WebRTC Audio Client:**
   - Replace `app.js` simulated UI with the official `livekit-client` JS SDK.
   - Capture live microphone audio via `navigator.mediaDevices.getUserMedia({ audio: true })`.
   - Publish live audio track to the LiveKit room.
   - Subscribe to the agent's published audio track and play back via Web Audio API.
5. **Implement Real STT/TTS or Local VAD:**
   - Integrate Silero VAD for accurate turn endpointing and barge-in interruption.
   - Connect streaming STT and TTS engines (or a local real-time pipeline like Faster-Whisper + Piper).

---

## 8. Required Changes Before the First Twilio Test

1. **Implement Twilio Media Streams WebSocket Server:**
   - Implement an actual asynchronous WebSocket server (`websockets` or `aiohttp`) listening on a dedicated endpoint (e.g., `/ws/twilio/media`).
2. **Audio Transcoding & Resampling Engine:**
   - Build a transcoding pipeline converting inbound 8kHz G.711 $\mu$-law audio to 16kHz/24kHz linear PCM for STT, and transcoding outbound TTS PCM back to 8kHz $\mu$-law for Twilio.
3. **Twilio Webhook Security Hardening:**
   - Add replay protection: verify the request timestamp is within a 5-minute drift window.
   - Enforce HTTPS URL scheme consistency when operating behind reverse proxies.
4. **SIP Alternative Architecture:**
   - As an alternative to WebSocket Media Streams, evaluate configuring a Twilio Elastic SIP Trunk pointing directly to LiveKit SIP Gateway, offloading audio transcoding to LiveKit.

---

## 9. Required Changes Before the First Exotel Test

1. **Discard Passthru Custom JSON Architecture:**
   - Remove the assumption that returning `{ "action": "connect_sip" }` works with Exotel.
2. **Implement SIP Trunk Interconnect:**
   - Configure Exotel to route calls to the Nexus LiveKit SIP Gateway via SIP trunking.
   - Configure SIP authentication (Digest Auth / IP Access Lists) between Exotel and the SIP Gateway.
3. **Implement Real TRAI DLT & NDNC APIs:**
   - Integrate with an authorized TRAI telemarketer scrubbing API to scrub outbound recipient lists prior to queueing.
   - Store and validate registered DLT PE IDs and Template IDs against the carrier database.
4. **Idempotency & Double-Dialing Prevention:**
   - Introduce idempotency keys in outbound call dispatchers to prevent simultaneous dialing when fallback triggers.

---

## 10. Automated Test Suite Audit & Gap Verification

The test suite was executed to verify existing tests and evaluate gap exposure tests:

### Command:
```bash
PYTHONPATH=poc/voice-agent poc/voice-agent/.venv/bin/pytest poc/voice-agent/tests/ -v
```

### Results Summary:
- **Total Tests:** 32 (28 baseline tests + 4 audit gap exposure tests)
- **Passing:** 32
- **Failing:** 0
- **Duration:** 0.63s

### Audit Gap Verification Tests (`tests/test_audit_gaps.py`):
1. `test_audit_gap_pii_leak_in_event_bus`: **PASSED (Confirms Vulnerability)** — Proves that `session.py` line 125 leaks unredacted credit card numbers inside `event.payload["raw_text"]`.
2. `test_audit_gap_aadhaar_unspaced_and_verhoeff`: **PASSED (Confirms Vulnerability)** — Proves that unspaced 12-digit numbers bypass Aadhaar redaction.
3. `test_audit_gap_toll_free_888_erroneously_blocked`: **PASSED (Confirms Vulnerability)** — Proves that legitimate toll-free 888 numbers are erroneously rejected as toll fraud.
4. `test_audit_gap_mcp_input_schema_never_validated`: **PASSED (Confirms Vulnerability)** — Proves that `MCPToolBridge` passes invalid types directly to handlers without validating input schemas.

### Coverage Limitations & Untested External Surfaces:
- **100% of network I/O is untested against external servers**: No tests verify connections to LiveKit SFU, Deepgram WSS, Cartesia WSS, ElevenLabs WSS, Twilio API, or Exotel API.
- **Audio pipeline quality is untested**: Zero testing of audio jitter, packet loss, acoustic echo cancellation (AEC), or codec compression artifacts.
- **Concurrency is untested**: State machines were tested with single callers; multi-tenant concurrent call load and memory contention remain unbenchmarked.

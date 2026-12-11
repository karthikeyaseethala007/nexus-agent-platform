# Nexus Voice Agent PoC: Architecture & Component Inventory

## 1. Architecture Overview

This proof of concept validates the **Nexus AI Voice Agent Architecture** in a sandboxed, development-only environment without cloud provisioning or real outbound calls.

It validates the hypothesis that **LiveKit Agents serves as the primary voice-agent framework**, while maintaining **Pipecat** as an independent adapter alternative.

```
+-------------------------------------------------------------------------------------------------------------------+
|                                                 INGRESS CHANNELS                                                  |
|       [Browser WebRTC Client]            [Twilio Media Streams / SIP]              [Exotel SIP / Webhook]         |
+-------------------------------------------------------------------------------------------------------------------+
                   |                                     |                                      |
                   | (HTML5 Audio / WebSocket)           | (Base64 PCMU Frames)                 | (G.711 A-law / Digest)
                   v                                     v                                      v
+-------------------------------------------------------------------------------------------------------------------+
|                                            TELEPHONY ADAPTER LAYER                                                |
|                                                                                                                   |
|   +------------------------------------+   +------------------------------------+   +-------------------------+   |
|   | TwilioAdapter                      |   | ExotelAdapter                      |   | CarrierCircuitBreaker   |   |
|   | - HMAC-SHA1 Signature Validator    |   | - Bearer Token Validator           |   | - Failure Threshold = 3 |   |
|   | - TwiML Stream Generator           |   | - DLT Template Validator           |   | - Auto-Fallback Router  |   |
|   | - Base64 8kHz PCMU Decoder         |   | - TRAI NDNC Scrubbing API          |   | - Half-Open Recovery    |   |
|   +------------------------------------+   +------------------------------------+   +-------------------------+   |
+-------------------------------------------------------------------------------------------------------------------+
                                                          |
                                                          v
+-------------------------------------------------------------------------------------------------------------------+
|                                        LIVEKIT PRIMARY VOICE RUNTIME                                              |
|                                                                                                                   |
|   +-----------------------------------------------------------------------------------------------------------+   |
|   | LiveKitVoiceAgent (`src/core/livekit_agent.py`)                                                           |   |
|   | - WebRTC / SIP Room Management                                                                            |   |
|   | - Track Publishing & Ingestion                                                                            |   |
|   | - Agent Participant State Machine                                                                         |   |
|   |                                                                                                           |   |
|   |   +---------------------------------------------------------------------------------------------------+   |   |
|   |   | VoiceSession (`src/core/session.py`)                                                              |   |   |
|   |   | - Conversation State: IDLE -> LISTENING -> PROCESSING -> SPEAKING -> INTERRUPTED                  |   |   |
|   |   | - Mandatory AI Disclosure & Consent Announcement                                                  |   |   |
|   |   | - Barge-In Engine: Instant Audio Buffer Flush on User Speech Onset                                |   |   |
|   |   | - Hard Call Duration Cap: 900s (15 min) Automatic Teardown                                         |   |   |
|   |   +---------------------------------------------------------------------------------------------------+   |   |
|   +-----------------------------------------------------------------------------------------------------------+   |
+-------------------------------------------------------------------------------------------------------------------+
                 |                                        |                                        |
                 v                                        v                                        v
+---------------------------------+      +---------------------------------+      +---------------------------------+
| SPEECH PROVIDER ABSTRACTION     |      | SCOPED MCP TOOL BRIDGE          |      | NON-BLOCKING n8n WORKFLOW BRIDGE|
|                                 |      |                                 |      |                                 |
| - MockSTT / MockTTS (Zero Key)  |      | - get_store_hours (Read-Only)   |      | - Asynchronous Background Task  |
| - Deepgram Nova-3 / Flux STT    |      | - check_appointment (Read-Only) |      | - Zero Pipeline Stalling        |
| - Cartesia Sonic-3.6 TTS        |      | - request_reschedule (Confirmed)|      | - Timeout (2s) & Exponential    |
| - ElevenLabs Flash v2.5 TTS     |      | - process_refund (Out-of-Band)  |      |   Backoff Retry Loop            |
| - Configurable via config.json  |      | - Acoustic Filler Trigger (>400ms)    | - Tenant/Agent Envelopes        |
+---------------------------------+      +---------------------------------+      +---------------------------------+
                                                          |
                                                          v
+-------------------------------------------------------------------------------------------------------------------+
|                                       SECURITY & COMPLIANCE GUARDRAILS                                            |
|                                                                                                                   |
|  - In-flight PII Redaction: Payment Cards (Luhn algorithm), US SSNs, Indian Aadhaar, Emails                       |
|  - Toll Fraud Shield: Blocked Patterns (1-900, 888, 809 premium international routes)                            |
|  - Calling Hours Enforcement: Restricts outbound calling strictly to 09:00 - 21:00 recipient time                 |
|  - Least Privilege: Level 3 Destructive Tools blocked without Out-of-Band SMS OTP / Supervisor confirmation       |
+-------------------------------------------------------------------------------------------------------------------+
```

---

## 2. Component and Dependency Inventory

| Component Module | File Path | Responsibilities & Protocol Handled |
| :--- | :--- | :--- |
| **Config Loader** | `src/config.py` | Strongly typed dataclasses; parses `config.example.json`. |
| **Event Bus** | `src/core/events.py` | Typed enum events for telemetry, transcripts, and lifecycle transitions. |
| **Security Guardrails** | `src/core/security.py` | Luhn PII redactor, HMAC signatures, toll fraud, calling hours, tool risk gates. |
| **Voice Session** | `src/core/session.py` | Reactive turn-taking state machine, barge-in buffer flush, conversation history. |
| **LiveKit Agent** | `src/core/livekit_agent.py` | Primary LiveKit Agents abstraction bridging WebRTC/SIP rooms to sessions. |
| **Speech Abstraction** | `src/speech/base.py` | BaseSTT and BaseTTS abstract classes with streaming iterators. |
| **Mock Speech Engine** | `src/speech/mock_speech.py` | Deterministic local STT/TTS for zero-credential offline testing. |
| **Deepgram Adapter** | `src/speech/deepgram_stt.py` | WebSocket URL generator for `nova-3` and `flux-general-multi`. |
| **Cartesia Adapter** | `src/speech/cartesia_tts.py` | Streaming payload builder for `sonic-3.6` state-space TTS. |
| **ElevenLabs Adapter** | `src/speech/elevenlabs_tts.py` | WebSocket streaming builder for `eleven_flash_v2_5`. |
| **Telephony Base** | `src/telephony/base.py` | Abstract BaseTelephonyAdapter, CallSessionInfo, and CallStatus enums. |
| **Twilio Adapter** | `src/telephony/twilio_adapter.py` | HMAC-SHA1 validator, TwiML `<Stream>` generator, Base64 PCMU codecs, clear packets. |
| **Exotel Adapter** | `src/telephony/exotel_adapter.py` | Indian DLT compliance verifier, TRAI NDNC scrubbing, and SIP Passthru JSON. |
| **Circuit Breaker** | `src/telephony/circuit_breaker.py` | Carrier failure threshold tracking, automatic fallback to backup carrier. |
| **Sample MCP Tools** | `src/tools/sample_tools.py` | Read-only, confirmed, and sensitive destructive tool definitions. |
| **MCP Bridge** | `src/tools/mcp_bridge.py` | Authorization verifier, execution timer, and acoustic filler trigger ($> 400\text{ ms}$). |
| **n8n Workflow Bridge**| `src/tools/n8n_bridge.py` | Fire-and-forget background async HTTP webhook dispatcher with retry loop. |
| **Web Server & UI** | `src/web/server.py` | Zero-dependency HTTP server, Web Audio canvas visualizer, transcript feed. |

### Dependency Footprint:
- **Python Version:** Python 3.10+ (Executed and validated under Python 3.14.6).
- **Core Runtime:** Pure Python standard library (`asyncio`, `dataclasses`, `hmac`, `hashlib`, `json`, `re`, `http.server`, `urllib`).
- **Development & Testing Only:** `pytest==9.2.0`, `pytest-asyncio==1.5.0` (installed exclusively in local virtualenv `.venv`).
- **Host Changes:** **Zero.** No system packages, no global pip packages, no external daemons.

---

## 3. Implementation Reality & Verification Status

*Documented in accordance with [VERIFICATION-REPORT.md](VERIFICATION-REPORT.md):*

| Subsystem | Functional Scope in PoC | Unimplemented / Real-World Delta |
| :--- | :--- | :--- |
| **LiveKit Agents** | In-memory session state machine facade | Requires official `livekit-agents` SDK, SFU container (`livekit/livekit-server`), WebRTC tracks, and Silero VAD |
| **Browser Audio** | Text HTTP `/api/simulate_turn` & synthetic canvas | Requires `getUserMedia()` microphone capture and WebRTC audio transport via `livekit-client` JS SDK |
| **Speech Providers** | WebSocket URL & JSON payload builders | Requires live WebSocket clients (`websockets`/`aiohttp`) and real streaming audio handlers |
| **Twilio Telephony** | Webhook HMAC-SHA1 validator, TwiML, & event parser | Requires WebSocket server (`/ws/twilio/media`), $\mu$-law/PCM audio resampler, and replay protection |
| **Exotel Telephony** | DLT/NDNC mock lookups & token check | Custom JSON (`action: connect_sip`) unsupported by Exotel; requires live SIP trunking to LiveKit SIP Gateway |
| **MCP Tools** | In-memory Python function dispatcher | Requires JSON-RPC 2.0 protocol over stdio/SSE and JSON Schema input validation |
| **n8n Bridge** | Mock asynchronous dispatcher with sleep | Tested in mock mode; requires testing against running n8n webhook instance |

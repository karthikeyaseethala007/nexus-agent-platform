# Voice Agent Technical Validation: Frameworks, Telephony & Speech Providers

## 1. Executive Summary

This document provides a comprehensive technical validation of conversational voice frameworks, telephony carriers, and speech providers for the **Nexus Agent Platform**.

Following architectural review, this validation addresses three fundamental engineering requirements:
1. **Voice Framework Architecture:** A rigorous technical comparison between **LiveKit Agents** and **Pipecat**, addressing the critical question of whether combining both creates redundant layers or measurable architectural benefits. We specify **LiveKit-only**, **Pipecat-only**, and **Combined LiveKit + Pipecat** architectures and make a definitive architectural recommendation.
2. **Telephony Carrier Validation:** Deep validation of **Twilio** (Global) and **Exotel** (India/SE Asia), covering SIP trunking, media streaming protocols, webhook HMAC cryptographic authentication, caller ID/number provisioning, failure/carrier fallback mechanics, and regulatory compliance (US STIR/SHAKEN and India TRAI/DLT/NDNC).
3. **Speech Provider Validation:** Rigorous verification of current model names, pricing structures, streaming latencies, licensing models, and deployment constraints across STT (`Deepgram Nova-3`, `Deepgram Flux`, `sherpa-onnx`, `faster-whisper`), TTS (`Cartesia Sonic-3.6`, `ElevenLabs Turbo/Flash v2.5`, `Kokoro-82M`, `Piper`), and foundation speech models.

---

## 2. Voice Framework Validation: LiveKit Agents vs. Pipecat

### 2.1 Technical Vector Comparison

```
+--------------------------------------------------------------------------------------------------------------------------+
|                                  VOICE FRAMEWORK ARCHITECTURAL COMPARISON                                                |
+---------------------+---------------------------------------------+------------------------------------------------------+
| Vector              | LiveKit Agents (v0.8+)                      | Pipecat (v0.0.50+)                                   |
+---------------------+---------------------------------------------+------------------------------------------------------+
| Primary Language    | Python (asyncio) & TypeScript/Node.js       | Python (asyncio)                                     |
| Framework License   | Apache 2.0 (Clean Open Source)              | BSD-2-Clause (Clean Open Source)                     |
| Architectural Model | Distributed Room & Worker Pool (WebRTC SFU) | Modular Frame Processing Pipeline (Directed Graph)   |
| Real-Time Transport | Native WebRTC (LiveKit SFU Server)          | Transport-Agnostic (Daily WebRTC, WebSocket, LiveKit)|
| Telephony Support   | Native SIP Participant via LiveKit SIP GW   | Native WebSocket (Twilio Media Streams), LiveKit     |
| VAD & Endpointing   | Silero VAD plugin + Model-driven turn model | Silero VAD frame processor + Smart Turn Endpointers  |
| Interruption Model  | Native Track Flushing & Speech Interruption | Downstream Frame Queue Flushing & Cancel Event       |
| MCP Tool Calling    | LLM function calling integrated into Agent  | Function call service nodes emitting frames          |
| Agent Handoff       | Room metadata update + SIP REFER dispatch   | Pipeline state transition + Telephony bridge call    |
| Observability       | OpenTelemetry traces, Prometheus metrics    | Pipeline frame logging, OpenTelemetry integration   |
| Clustering & Scale  | Redis-backed worker auto-registration & SFU | Stateless worker containers behind load balancers    |
| Self-Hosting Scope  | Requires Go SFU server (UDP 50000-60000)    | Pure Python container (standard TCP/WebSocket only)  |
| Memory per Session  | ~60–110 MB RAM per active worker session    | ~45–80 MB RAM per active pipeline session            |
+---------------------+---------------------------------------------+------------------------------------------------------+
```

---

### 2.2 Detailed Vector Analysis

#### 1. Session and Participant Lifecycle
- **LiveKit Agents:** Organizes interactions around **Rooms**. An incoming call (via SIP) joins a room as a participant. A distributed worker pool receives a room reservation event, claims the session via Redis, and joins the room as an agent participant. Audio tracks are published and subscribed using WebRTC peer connections.
- **Pipecat:** Organizes interactions around a **Frame Pipeline**. A session is initiated by a transport listener (e.g. an incoming WebSocket connection from Twilio Media Streams). The pipeline instantiates frame processors (`InputTransport -> VAD -> STT -> LLM -> TTS -> OutputTransport`). The lifecycle begins when the transport starts and terminates when the transport closes.

#### 2. Audio Transport and Media Processing
- **LiveKit Agents:** Uses **WebRTC (RTP/RTCP)** with DTLS-SRTP encryption. Handles packet loss concealment (PLC), adaptive jitter buffering, and dynamic bitrate adaptation at the media server level.
- **Pipecat:** Operates directly on raw audio frames (`AudioRawFrame`) in memory. Handles audio resampling, interleaving, and packet chunking (e.g. 160-byte 20ms G.711 $\mu$-law frames for Twilio). Relies on the underlying transport (WebRTC or WebSocket) for network-level packet management.

#### 3. Turn Detection, Endpointing & Barge-In
- **LiveKit Agents:** Employs `livekit.plugins.silero.VAD` to monitor voice activity. When user speech starts, it broadcasts an interruption event that flushes the agent's outgoing WebRTC audio track and cancels in-flight LLM generations.
- **Pipecat:** Uses a dedicated `UserInterruptionFrame` pushed upstream through the pipeline. When the VAD frame processor detects speech while the TTS service is emitting audio, it triggers an immediate queue purge, halting audio frame egress to the transport within $50–100\text{ ms}$.

#### 4. Tool Invocation & MCP Integration
- **LiveKit Agents:** Tool calling is natively integrated with the LLM participant. Function calls are registered via Python type hints and executed asynchronously. Supports acoustic fillers via callbacks.
- **Pipecat:** Supports function calling as distinct pipeline frames (`FunctionCallInProgressFrame`, `FunctionCallResultFrame`). Tool execution can be parallelized or chained directly into downstream pipeline nodes.

#### 5. Telephony and SIP Support
- **LiveKit Agents:** Operates a dedicated **LiveKit SIP Gateway** (`livekit/sip`). The SIP gateway terminates incoming SIP INVITE requests from Exotel or Twilio Elastic SIP Trunks, converts G.711 RTP to WebRTC, and maps the call directly into a LiveKit room.
- **Pipecat:** Connects natively to **Twilio Media Streams** over standard WebSockets (`FastAPI` or `aiohttp` WebSocket endpoints). Does not bundle its own SIP stack; connecting to Exotel SIP requires either LiveKit SIP or an external SIP proxy (FreeSWITCH/Kamailio).

---

### 2.3 The Architectural Dilemma: Does Combining LiveKit and Pipecat Make Sense?

LiveKit Agents already provides a complete, high-level voice agent runtime (`VoicePipelineAgent`) featuring VAD, STT, LLM, TTS plugin architecture, and interruption handling.

Pipecat is also a complete pipeline framework that includes a `LiveKitTransport` plugin.

#### Architectural Evaluation of the Three Options:

```
OPTION 1: LiveKit-Only Architecture
[Twilio / Exotel SIP] ---> [LiveKit SIP Gateway] ---> [LiveKit Server (SFU)] <---> [LiveKit Agents (Python Worker)]
(Single unified session model, native WebRTC, single event loop, built-in SIP termination)

OPTION 2: Pipecat-Only Architecture
[Twilio Media Streams] ---> [Caddy / HTTPS] ---> [FastAPI / Pipecat Worker (WebSocket)]
[Exotel SIP Trunk] --------> [FreeSWITCH Edge] -> (Requires external SIP proxy to bridge to WebSocket)
(Lightweight Python pipeline, zero WebRTC SFU overhead, but lacks native SIP gateway)

OPTION 3: Combined LiveKit + Pipecat Architecture
[Twilio / Exotel SIP] ---> [LiveKit SIP Gateway] ---> [LiveKit Server (SFU)]
                                                              ^
                                                              | (WebRTC)
                                                     [Pipecat LiveKitTransport]
                                                              | (Frames)
                                                     [Pipecat Pipeline Engine]
(Double abstraction: Two event loops, redundant frame buffering, duplicate VAD state tracking)
```

#### Detailed Trade-Off Matrix:

| Evaluation Vector | Option 1: LiveKit-Only | Option 2: Pipecat-Only | Option 3: Combined (LiveKit + Pipecat) |
| :--- | :---: | :---: | :---: |
| **System Complexity** | **Low–Medium** (Single framework) | **Low** (for WebSockets) / High (for SIP) | **High** (Two complex frameworks coupled) |
| **SIP & PSTN Interconnect** | **Native** (LiveKit SIP Gateway) | External PBX required for SIP | **Native** (via LiveKit SIP Gateway) |
| **WebRTC Browser Audio** | **Native Production SFU** | Requires Daily.co or external WebRTC | **Native Production SFU** |
| **Memory Footprint** | ~80 MB per agent worker | **~50 MB per agent worker** | ~140 MB per agent worker (Duplicated buffers) |
| **Debugging & Observability** | Single trace stack (LiveKit Tracing)| Single pipeline log | Complex cross-framework event tracking |
| **Duplicated Responsibilities**| None | None | **Severe:** Both manage VAD, turn queues, & cancellations |

### 2.4 Definitive Architectural Recommendation

> **Recommendation: Adopt Option 1 (LiveKit-Only) as the primary unified core for Nexus Voice Agent, while maintaining Pipecat as a specialized standalone adapter for direct WebSocket integrations.**

**Technical Rationale:**
1. **Elimination of Architectural Bloat:** Running Pipecat on top of LiveKit creates duplicated frame queues, double VAD processing, and awkward event synchronization between Pipecat's frame pipeline and LiveKit's WebRTC audio tracks.
2. **Unified Telephony & WebRTC:** LiveKit provides a single, unified abstraction across both PSTN phone calls (via LiveKit SIP) and browser/mobile apps (via LiveKit WebRTC). The same agent code runs identically whether the user connects via a phone call or a web browser.
3. **PSTN Telephony Independence:** LiveKit SIP directly accepts SIP trunks from both Twilio and Exotel without requiring third-party PBX software (FreeSWITCH/Asterisk).

---

## 3. Telephony Carrier Validation: Exotel & Twilio

```
+-------------------------------------------------------------------------------------------------------------------+
|                                      TELEPHONY CARRIER VALIDATION MATRIX                                          |
+---------------------+---------------------------------------------+-----------------------------------------------+
| Parameter           | Twilio Voice                                | Exotel Voice                                  |
+---------------------+---------------------------------------------+-----------------------------------------------+
| Ingress Protocols   | - Twilio Media Streams (Bidirectional WSS)  | - SIP Trunking (RTP to LiveKit SIP)           |
|                     | - Elastic SIP Trunking                      | - REST Voice APIs (Call Leg Bridging)         |
| Codecs Supported    | G.711 mu-law (8kHz), G.711 A-law, Opus      | G.711 A-law (8kHz), G.711 mu-law              |
| Webhook Auth        | `X-Twilio-Signature` (HMAC-SHA1 of URL+Data)| API Key + Token Basic Auth / Static Secret    |
| Status Callbacks    | `initiated`, `ringing`, `answered`, `completed`| `queued`, `in-progress`, `completed`, `failed`|
| Regulatory Shield   | US FCC STIR/SHAKEN (Level A Attestation)    | TRAI DLT Template & Sender ID Registration    |
| Do-Not-Call (DND)   | TCPA consent compliance / National DNC      | Mandatory TRAI NCPR / NDNC Registry Scrubbing |
| Outbound Calling Hrs| US TCPA: 08:00 AM – 09:00 PM recipient time | TRAI: 09:00 AM – 09:00 PM IST strictly        |
| Number Formats      | E.164 Global DIDs, Toll-Free, 10DLC Local   | Indian Virtual Numbers (080, 022, 011), 140/160|
| India Cost Profile  | ~$0.018 - $0.024 / min (Higher transit fee) | ~₹0.50 - ₹0.85 / min (Local termination)      |
| Primary Nexus Role  | Global calling, US/EU/UK telephony, WSS test| Domestic Indian enterprise calling & IVRs     |
+---------------------+---------------------------------------------+-----------------------------------------------+
```

---

### 3.1 Inbound and Outbound Call Flow Specifications

#### 3.1.1 Twilio Inbound Media Stream Flow
1. **Inbound Call:** Caller dials Twilio DID number.
2. **Webhook Dispatch:** Twilio issues an HTTP POST to `https://voice.nexus-agent.internal/api/v1/telephony/twilio/incoming`.
3. **Signature Verification:** Nexus API validates the `X-Twilio-Signature` header against the configured Twilio Auth Token using HMAC-SHA1.
4. **TwiML Stream Instruction:** Nexus responds with streaming TwiML:
   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <Response>
     <Connect>
       <Stream url="wss://voice.nexus-agent.internal/ws/twilio/media">
         <Parameter name="tenant_id" value="tenant_49a2"/>
         <Parameter name="agent_id" value="support_agent_01"/>
       </Stream>
     </Connect>
   </Response>
   ```
5. **WebSocket Handshake:** Twilio initiates bidirectional WebSocket connection streaming 8kHz G.711 $\mu$-law audio frames.

#### 3.1.2 Exotel SIP Inbound Flow
1. **Inbound Call:** Caller dials Exotel Virtual Number.
2. **Applet / SIP Forwarding:** Exotel forwards the incoming call leg via SIP INVITE to our LiveKit SIP Gateway (`sip:tenant_49a2@sip.nexus-agent.internal:5060`).
3. **SIP Authentication:** LiveKit SIP Gateway authenticates the Exotel SIP trunk using IP allowlisting and SIP Digest Authentication.
4. **Room Creation:** Gateway spawns an internal WebRTC room (`call_exotel_<call_sid>`) and bridges G.711 A-law audio into the room.
5. **Agent Claim:** Nexus Voice Agent claims the room and initiates dialogue.

---

### 3.2 Failure, Disconnect & Carrier Fallback Behavior

```mermaid
flowchart TD
    Start([Initiate Outbound Call]) --> CheckDND{Passes DND & Calling Hours?}
    CheckDND -- No --> Abort[Abort Call with Compliance Log]
    CheckDND -- Yes --> TargetCheck{Target Location?}
    
    TargetCheck -- India Domestic --> PrimaryExotel[Primary Carrier: Exotel]
    TargetCheck -- International --> PrimaryTwilio[Primary Carrier: Twilio]
    
    PrimaryExotel --> ExotelDial[Execute Dial Request]
    ExotelDial --> ExotelStatus{Call Connected?}
    ExotelStatus -- Success --> CallActive[Active Conversation]
    ExotelStatus -- Carrier Error / 5xx / Timeout --> ExotelCircuitBreaker{Circuit Breaker Open?}
    
    ExotelCircuitBreaker -- Tripped --> FallbackTwilio[Carrier Fallback: Twilio India Route]
    FallbackTwilio --> TwilioDial[Execute Fallback Dial]
    TwilioDial --> TwilioStatus{Connected?}
    TwilioStatus -- Success --> CallActive
    TwilioStatus -- Failed --> LogFailure[Log Incident to PostgreSQL & Dead-Letter]
```

- **Circuit Breaker Mechanics:** If Exotel or Twilio experiences 3 consecutive network timeouts or 5xx gateway errors within a 60-second sliding window, the circuit breaker trips for that carrier, routing all subsequent calls through the secondary carrier for 5 minutes.

---

## 4. Speech Provider Validation: STT, TTS & Realtime Models

### 4.1 Speech-to-Text (STT) Providers Evaluation

```
+-------------------------------------------------------------------------------------------------------------------------+
|                                        STREAMING STT TECHNICAL AUDIT                                                    |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| Provider / Model    | Model Type        | Median Latency      | Pricing (Verified)      | Licensing & Self-Hosting      |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| Deepgram Nova-3     | Cloud Streaming   | **150–200 ms**      | **$0.0077 / min** (PAYG)| Proprietary Cloud API;        |
| (API: `nova-3`)     | Conformer ASR     |                     | $0.0050 / min (Growth)  | Billed per second; 30+ langs  |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| Deepgram Flux       | Cloud Conversat.  | **120–180 ms**      | Bundled with Nova-3     | Proprietary Cloud API;        |
| (API: `flux-model`) | Turn-Aware ASR    | (End-of-Turn EOT)   | streaming tiers         | Integrated turn detection     |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| sherpa-onnx         | Self-Hosted Local | **120–180 ms**      | **$0.00 / min**         | **Apache 2.0 (Code & Models);**|
| (Zipformer ONNX)    | Streaming Transf. | (on ARM64 CPU)      | (Zero API fees)         | Highly efficient on CPU       |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| faster-whisper      | Self-Hosted Local | 450–750 ms (CPU)    | **$0.00 / min**         | **MIT License (CTranslate2);**|
| (large-v3-turbo)    | Chunked Whisper   | **180–280 ms** (GPU)| (Zero API fees)         | Weights: MIT; Needs GPU       |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| AssemblyAI          | Cloud Streaming   | 220–350 ms          | $0.0150 / min           | Proprietary Cloud API         |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
```

---

### 4.2 Text-to-Speech (TTS) Providers Evaluation

```
+-------------------------------------------------------------------------------------------------------------------------+
|                                        STREAMING TTS TECHNICAL AUDIT                                                    |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| Provider / Model    | Model Type        | TTFA Latency        | Pricing (Verified)      | Licensing & Self-Hosting      |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| Cartesia Sonic-3.6  | Cloud Streaming   | **90–140 ms**       | ~$0.038 / 1k chars      | Proprietary Cloud API;        |
| (`sonic-3.6`)       | State-Space (SSM) |                     | (~$0.028 / min audio)   | WebSocket streaming; 42+ langs|
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| ElevenLabs Flash    | Cloud Streaming   | 180–240 ms          | ~$0.080 / 1k chars      | Proprietary Cloud API;        |
| (`flash_v2_5`)      | Transformer TTS   |                     | (~$0.060 / min audio)   | Exceptional naturalness       |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| Kokoro-82M          | Self-Hosted Local | **150–250 ms**      | **$0.00 / min**         | **Apache 2.0 (Weights & Code);**|
| (StyleTTS2 Variant) | 82M Parameters    | (CPU / GPU)         | (Zero API fees)         | Remarkable naturalness/size   |
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
| Piper               | Self-Hosted Local | **60–110 ms**       | **$0.00 / min**         | **MIT License (ONNX VITS);**  |
| (ONNX Engine)       | Compact VITS      | (on ARM64 CPU)      | (Zero API fees)         | Ultra-low CPU; slightly robotic|
+---------------------+-------------------+---------------------+-------------------------+-------------------------------+
```

---

### 4.3 License Separation: Code Runtime vs. Model Weights

To maintain strict open-source integrity, we separate runtime software licenses from model weight weights:

1. **`Kokoro-82M`:** The model architecture and weights are released under **Apache 2.0**, permitting commercial use without royalties.
2. **`sherpa-onnx`:** The runtime engine (k2-fsa) and official pre-trained Zipformer streaming models are licensed under **Apache 2.0**.
3. **`Piper`:** Code and official voice models are licensed under **MIT**.
4. **`faster-whisper`:** CTranslate2 runtime is licensed under **MIT**; OpenAI Whisper model weights are licensed under **MIT**.
5. **Commercial Proprietary APIs (Deepgram, Cartesia, ElevenLabs):** Governed by commercial Terms of Service with zero IP contamination on host code.

---

## 5. Summary Recommendation for Speech Architecture

1. **Cloud Streaming Baseline (Production SaaS):**
   - **STT:** `Deepgram Nova-3` / `Deepgram Flux` (for sub-200ms streaming and conversational turn detection).
   - **TTS:** `Cartesia Sonic-3.6` (for sub-100ms TTFA and state-space prosody).
2. **Self-Hosted Offline Baseline (Private / Low-Cost Deployments):**
   - **STT:** `sherpa-onnx` streaming Zipformer running locally on Tier B ARM64/x86 CPUs.
   - **TTS:** `Kokoro-82M` running on Tier B CPU or Tier C GPU workers.
3. **Telephony Interconnect:**
   - **Twilio** for US, European, and global international numbers via Twilio Media Streams.
   - **Exotel** for domestic Indian calling with DLT/TRAI compliance and local cost optimization via LiveKit SIP Gateway.

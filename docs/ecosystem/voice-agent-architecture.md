# Nexus Voice Agent Service: Architectural Specification & System Design

## 1. Executive Overview

The **Nexus Voice Agent Service** is a high-performance, real-time conversational voice subsystem engineered to power interactive voice applications across four operational channels:
1. **Inbound PSTN Calls:** Customer support, inbound lead qualification, interactive voice response (IVR).
2. **Outbound PSTN Calls:** Appointment reminders, authorized customer notifications, surveys, proactive outreach.
3. **Browser & Mobile WebRTC:** Voice-enabled web applications, hands-free assistant interfaces, interactive 3D avatars.
4. **Business Workflow Automation:** Real-time telephony integrated with n8n triggers, CRM databases, and external MCP tools.

The service is natively integrated with the **Nexus Supervisor**, the **Central Model Manager**, the **Capability Registry**, the **MCP Tool Execution Layer**, and **PostgreSQL/pgvector** semantic memory.

---

## 2. End-to-End System Architecture

```
+-------------------------------------------------------------------------------------------------------------------+
|                                                 EXTERNAL CHANNELS                                                 |
|    [Public PSTN Phone Callers]           [Web / Mobile WebRTC Clients]          [n8n Webhook / API Triggers]       |
+-------------------------------------------------------------------------------------------------------------------+
                     |                                       |                                   |
         (SIP / Media Streams)                           (WebRTC)                       (REST / gRPC)
                     v                                       v                                   v
+-------------------------------------------------------------------------------------------------------------------+
|                                            TELEPHONY & INGRESS GATEWAY                                            |
|                                                                                                                   |
|   +------------------------------------+   +------------------------------------+   +-------------------------+   |
|   | Twilio Adapter                     |   | Exotel Adapter                     |   | LiveKit WebRTC SFU      |   |
|   | - Media Streams (WebSocket)        |   | - SIP Trunking Bridge              |   | - Browser Data/Audio    |   |
|   | - REST API Outbound Dialer         |   | - Voice Call APIs (India/SE Asia)  |   | - DTLS-SRTP / Opus      |   |
|   +------------------------------------+   +------------------------------------+   +-------------------------+   |
+-------------------------------------------------------------------------------------------------------------------+
                                                          |
                                          (Bidirectional Audio Frames)
                                                          v
+-------------------------------------------------------------------------------------------------------------------+
|                                             NEXUS VOICE AGENT RUNTIME                                             |
|                                         (Deployed on Tier B / Tier C Worker)                                      |
|                                                                                                                   |
|   +-----------------------------------------------------------------------------------------------------------+   |
|   |                                          STREAMING PIPELINE ORCHESTRATOR                                  |   |
|   |                                                                                                           |   |
|   |   +-------------------+     +--------------------+     +---------------------+     +------------------+   |   |
|   |   | Audio Ingest &    | --> | Voice Activity     | --> | Streaming STT       | --> | Semantic Turn    |   |   |
|   |   | Codec Resampling  |     | Detection (VAD)    |     | (Deepgram/Sherpa)   |     | Boundary Parser  |   |   |
|   |   +-------------------+     +--------------------+     +---------------------+     +------------------+   |   |
|   |                                                                                             |             |   |
|   |   +-----------------------------------------------------------------------------------------+             |   |
|   |   |                                                                                                       |   |
|   |   v                                                                                                       |   |
|   |   +-----------------------------------+               +-----------------------------------------------+   |   |
|   |   | Real-Time LLM / Reasoning Loop    | <-----------> | Dynamic MCP Tool Invocation Engine            |   |   |
|   |   | (Central Model Manager Routing)   |               | (Mid-call CRM lookups, booking, n8n triggers) |   |   |
|   |   +-----------------------------------+               +-----------------------------------------------+   |   |
|   |                   |                                                                                       |   |
|   |                   v                                                                                       |   |
|   |   +-----------------------------------+               +-----------------------------------------------+   |   |
|   |   | Streaming TTS Synthesizer         | ------------> | Barge-In & Interruption Monitor               |   |   |
|   |   | (Cartesia / Kokoro / Piper)       |               | (Flushes audio buffer on user speech onset)   |   |   |
|   |   +-----------------------------------+               +-----------------------------------------------+   |   |
|   +-----------------------------------------------------------------------------------------------------------+   |
+-------------------------------------------------------------------------------------------------------------------+
                                                          |
                                                          v
+-------------------------------------------------------------------------------------------------------------------+
|                                         CONTROL PLANE INTEGRATIONS (TIER A)                                       |
|                                                                                                                   |
|  [Nexus Supervisor]       [Central Model Manager]   [Credential Vault]   [Postgres + pgvector]   [n8n Engine]     |
|  - Lifecycle Management   - Token Cost Tracking     - Exotel/Twilio Keys - Call History & Memory - Approvals &    |
|  - State Machine & Jury   - Model Failover Routing  - AES-256-GCM        - Encrypted Transcripts - CRM Syncs      |
+-------------------------------------------------------------------------------------------------------------------+
```

---

## 3. Core Architectural Subsystems

### 3.1 Telephony Ingress & Codec Transcoding
- **Telephony Ingestion:**
  - **Twilio Channel:** Establishes a bidirectional WebSocket connection via Twilio Media Streams (`<Connect><Stream url="wss://..."/></Connect>`), receiving raw 8,000Hz 8-bit $\mu$-law audio packets (160 bytes per 20ms frame).
  - **Exotel Channel:** Interconnects via SIP Trunking into our LiveKit SIP gateway or FreeSWITCH edge, receiving 8,000Hz G.711 A-law / $\mu$-law RTP streams.
  - **Browser Channel:** Connects directly via WebRTC using 48,000Hz Opus stereo/mono codecs.
- **Audio Resampling Engine:**
  - High-performance linear or polyphase resampler converts incoming telephony audio ($8\text{ kHz}$) to the internal pipeline rate ($16\text{ kHz}$ for STT/VAD).
  - Resamples outgoing TTS audio ($24\text{ kHz}$ or $44.1\text{ kHz}$) down to $8\text{ kHz}$ G.711 for telephony, or encapsulates into Opus for WebRTC.

---

### 3.2 Conversational State Machine & Interruption Control
To deliver human-like conversation, the Voice Agent Runtime implements a state machine governed by continuous Voice Activity Detection (VAD):

```mermaid
stateDiagram-v2
    [*] --> Listening
    Listening --> UserSpeaking: VAD Speech Start Detected
    UserSpeaking --> UserSpeaking: Streaming STT Accumulates Tokens
    UserSpeaking --> Processing: VAD Silence Timeout (250-400ms) + Semantic EOT
    Processing --> Speaking: First TTS Audio Chunk Emitted
    Speaking --> Listening: TTS Playback Completed
    Speaking --> Interrupted: User Speech Detected During Playback
    Interrupted --> UserSpeaking: Flush Audio Buffer, Cancel LLM Generation
```

#### Low-Latency Barge-In Handling:
1. When the agent is in the `Speaking` state (pushing audio chunks to the caller), the VAD continues monitoring the caller's incoming audio stream.
2. If the user begins speaking and speech persists beyond the **Barge-In Confirmation Window** ($120\text{ ms}$ to filter coughs/clicks):
   - An immediate `CLEAR_BUFFER` packet is sent to Twilio / Exotel / WebRTC to halt client audio playback instantly.
   - The active LLM streaming generation token stream is cancelled.
   - The active TTS synthesis pipeline is flushed.
   - The conversational state transitions back to `UserSpeaking`, capturing the user's new utterance seamlessly.

---

### 3.3 Mid-Call MCP Tool Invocation & n8n Integration

Voice agents frequently need to query external databases, check calendar availability, or trigger actions while maintaining conversational continuity.

```mermaid
sequenceDiagram
    autonumber
    actor Caller as Customer (Phone)
    participant Voice as Nexus Voice Agent
    participant LLM as Central Model Manager
    participant MCP as Capability Registry (MCP)
    participant N8N as n8n Orchestrator
    participant CRM as Business CRM / DB

    Caller->>Voice: "Can I reschedule my appointment to tomorrow at 3 PM?"
    Voice->>LLM: Streamed transcript + Conversation Context
    Note over LLM: Model selects tool call:<br/>check_calendar_slot(date="tomorrow", time="15:00")
    LLM-->>Voice: Tool Call Instruction
    Voice-->>Caller: "Let me check availability for tomorrow at 3 PM..." (Filler TTS)
    Voice->>MCP: Execute check_calendar_slot
    MCP->>N8N: Webhook / Trigger Node
    N8N->>CRM: Query Calendar API
    CRM-->>N8N: Slot Available (true)
    N8N-->>MCP: Confirmation Payload
    MCP-->>Voice: Tool Output: {available: true, slot_id: "slot_892"}
    Voice->>LLM: Tool Result Context
    LLM-->>Voice: "That slot is wide open. Shall I go ahead and book it for you?"
    Voice-->>Caller: Synthesized Speech (TTS)
```

#### Latency Mitigation for Tool Calls:
- **Acoustic Fillers:** When a tool call requires more than $400\text{ ms}$, the Voice Runtime automatically triggers a contextual conversational filler (e.g. *"Checking that for you right now..."*, *"One moment please..."*) to prevent unnatural dead air.
- **Speculative Tool Calling:** Where possible, read-only tools (e.g. customer identity verification, recent order lookup) are triggered proactively as soon as intent is detected in partial STT transcripts.

---

### 3.4 Inbound & Outbound Call Flow Specifications

#### Inbound Call Sequence:
1. **PSTN Arrival:** Call arrives at Twilio or Exotel DID number.
2. **Webhook Intake:** Carrier dispatches inbound webhook to Nexus Gateway (`POST /api/v1/voice/inbound`).
3. **Tenant & DID Resolution:** Gateway resolves the DID against tenant configuration, retrieving the assigned Agent ID, voice persona, language, and system prompt.
4. **Legal Consent Announcement:** Plays mandatory two-party call recording disclosure: *"This call may be recorded for quality and security purposes."*
5. **Session Spawning:** Worker allocates isolated session context, attaches pgvector memory, and begins the conversational loop with the agent's greeting.

#### Outbound Call Sequence:
1. **Trigger:** n8n workflow or REST API initiates call request (`POST /api/v1/voice/outbound`).
2. **Pre-Dial Compliance Check:**
   - Verifies customer opt-in consent record.
   - Checks National Do-Not-Call (NDNC / DND) database (mandatory in India/TRAI and US/TCPA).
   - Validates allowable calling hours (e.g. 09:00 - 21:00 recipient local time).
3. **Dialing:** Initiates call via Exotel API (`POST /v1/Accounts/{AccountSid}/Calls/connect`) or Twilio REST API.
4. **Answering Machine Detection (AMD):** Listens for human speech vs. voicemail beep.
5. **Agent Connection:** Bridges call leg to Voice Agent Runtime upon human answer.

---

### 3.5 Human Handoff & Escalation Protocol

When an escalation trigger occurs (customer sentiment score drops, caller requests a human, or confidence threshold falls below $70\%$):
1. **Warm Handoff State:** The voice agent states: *"I'm transferring you to a human specialist right now. Please hold for just a moment."*
2. **Context Compilation:** The agent compiles a structured **Call Summary** containing:
   - Verified caller identity and account number.
   - Core problem statement and attempted troubleshooting steps.
   - Complete live call transcript with sentiment markers.
3. **Telephony Bridge Transfer:**
   - **Twilio:** Dispatches a `<Dial><Number>+1XXXXXXXXXX</Number></Dial>` TwiML instruction or initiates a SIP REFER transfer to the call center PBX.
   - **Exotel:** Invokes Exotel Call Transfer API to bridge the customer leg to the human agent extension.
4. **Whisper Mode:** Before bridging, the system can optionally play an automated 5-second audio whisper to the human operator summarizing the customer's issue.

---

## 4. Multi-Tenant Isolation & Security Architecture

For SaaS deployment, Nexus implements strict logical and data isolation:

```
+-----------------------------------------------------------------------------------+
|                           TENANT ISOLATION ARCHITECTURE                           |
|                                                                                   |
|   +---------------------------------------------------------------------------+   |
|   | TENANT CONTEXT (UUID: tenant_8a92...)                                     |   |
|   |                                                                           |   |
|   |  - Telephony Credentials: Encrypted in Credential Vault (Unique Subdomain)|   |
|   |  - Assigned DID Numbers: E.164 phone numbers mapped exclusively to Tenant |   |
|   |  - Voice Agents: Custom prompts, persona voices, model parameters         |   |
|   |  - MCP Tool Permissions: RBAC-scoped tool whitelist (No raw shell/DB)    |   |
|   |  - Database Schema: PostgreSQL Row-Level Security (RLS) on `tenant_id`    |   |
|   |  - Audio Storage: S3/MinIO bucket prefix `/tenants/{tenant_id}/recordings/`|   |
|   |  - Spending Limits: Hard monthly concurrency, minute, and dollar caps     |   |
|   +---------------------------------------------------------------------------+   |
+-----------------------------------------------------------------------------------+
```

1. **Row-Level Security (RLS):** All call logs, transcripts, customer contacts, and analytics records in PostgreSQL enforce `tenant_id` RLS policies.
2. **Credential Isolation:** Each tenant brings their own or uses assigned Twilio/Exotel credentials stored with AES-256-GCM encryption in the Nexus Credential Vault.
3. **Strict Tool Scoping:** Voice agents cannot execute destructive tools (e.g. refund processing, database modifications) without an explicit approval token or human confirmation.


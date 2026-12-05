# Nexus Agent Platform: Voice Agent PoC Integration Map
## Component Migration, Refactoring Taxonomy & Unified Authorization Handshake

- **Document ID:** `NEXUS-MIG-001`
- **Phase:** 3A.2 (Architecture Corrections and Infrastructure Design Validation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `consolidated-target-architecture.md`, `multi-tenant-data-model.md`, `unified-runtime-api.md`

---

## 1. Executive Summary & Migration Strategy

The **Nexus Voice Agent Proof-of-Concept (PoC)** in `poc/voice-agent/` has validated the core technical primitives: LiveKit SFU integration, Silero VAD, polyphase audio resampling, PostgreSQL connection pooling, and multi-worker telephony persistence.

This document maps every existing PoC component into the consolidated multi-tenant architecture, classifying each into:
1. **Direct Reuse:** Battle-tested modules that integrate directly with zero or minor configuration updates.
2. **Needs Refactoring:** Working logic that must be adapted to consume multi-tenant context, RLS policies, and the unified Agent Runtime.
3. **Mock / Incomplete:** Test harnesses, stubs, and simulated carriers requiring replacement with production SDK clients in Phase 3B.

---

## 2. Component Migration Taxonomy

| Existing PoC Path | Consolidated Architecture Target | Classification | Detailed Refactoring & Integration Directives |
| :--- | :--- | :---: | :--- |
| `src/core/livekit_worker.py` | `Layer C: Voice Agent Worker` | **Needs Refactoring** | Inject tenant authentication context from room metadata into worker session; subscribe to cluster Redis heartbeat. |
| `src/core/livekit_agent.py` | `Layer C: Voice Agent Core` | **Needs Refactoring** | Decouple hardcoded prompts; resolve dynamic system prompts and model policies from the **Agent Registry** via API. |
| `src/core/session.py` | `Layer A: Session Lifecycle Manager` | **Direct Reuse** | Proven session state machine (`initiated` $\rightarrow$ `in_progress` $\rightarrow$ `completed`) maps directly to `conversations`. |
| `src/core/security.py` | `Layer A: LiveKit Token Vault` | **Needs Refactoring** | Short-lived HS256 LiveKit JWT generator is reused; expand to validate tenant ID claim and room prefix whitelist. |
| `src/core/observability.py` | `Layer D: Telemetry & Tracing` | **Direct Reuse** | OpenTelemetry spans and Prometheus metric counters integrate directly into the platform collector. |
| `src/web/server.py` | `Layer A: Nexus Control API` | **Needs Refactoring** | Refactor from standalone PoC server into FastAPI modular routers (`/api/v1/runtime/voice/*`, `/telephony/*`); add RLS middleware. |
| `src/telephony/twilio_adapter.py` | `Layer B: Twilio Gateway Adapter` | **Direct Reuse** | Inbound TwiML generation, status callback parsing, and REST outbound dialer logic are fully reusable. |
| `src/telephony/twilio_stream_handler.py`| `Layer B: Twilio Media Stream Bridge` | **Direct Reuse** | WebSocket 8kHz $\mu$-law frame parser, barge-in `clear` event dispatcher, and `mark` synchronization are fully functional. |
| `src/telephony/exotel_adapter.py` | `Layer B: Exotel Gateway Adapter` | **Needs Refactoring** | Update regional endpoint mapping (`api.exotel.com` vs `api.in.exotel.com`); eliminate custom Passthru JSON assumptions. |
| `src/telephony/exotel_stream_handler.py`| `Layer B: Exotel Voicebot Bridge` | **Needs Refactoring** | Align frame format with official Exotel **AgentStream WSS** specification (bidirectional 8kHz PCM/$\mu$-law). |
| `src/telephony/persistence.py` | `Layer E: PostgreSQL Data Layer` | **Needs Refactoring** | Multi-worker connection pool (`psycopg_pool`) is proven; update SQL queries to include `tenant_id` and RLS `SET LOCAL`. |
| `src/telephony/codecs.py` | `Layer C: Audio DSP Transcoder` | **Direct Reuse** | Polyphase sinc resampling ($8\text{ kHz} \leftrightarrow 16/24\text{ kHz}$) and anti-aliasing filters are optimized and tested. |
| `src/telephony/circuit_breaker.py` | `Layer D: Reliability Service` | **Direct Reuse** | Token bucket rate limiters and circuit breakers for external provider calls are directly reusable. |
| `src/telephony/compliance.py` | `Layer A: Telecom Compliance Filter` | **Needs Refactoring** | Expand DLT template validation and TRAI calling-window rules to integrate with tenant configuration. |
| `src/speech/deepgram_stt.py` | `Layer C: STT Provider Adapter` | **Direct Reuse** | Streaming WebSocket client for Deepgram Nova-3 is implemented and operational. |
| `src/speech/cartesia_tts.py` | `Layer C: TTS Provider Adapter` | **Direct Reuse** | Streaming WebSocket client for Cartesia Sonic-3.6 is implemented and operational. |
| `src/speech/mock_speech.py` | `Test Harness: Mock Speech` | **Mock / Preserved** | Preserve in `tests/` for continuous integration (CI) clean-room testing without incurring paid provider fees. |
| `src/tools/mcp_bridge.py` | `Layer D: MCP Tool Hub` | **Needs Refactoring** | Bind tool calls to declarative agent version manifests; route execution through sandboxed container runners. |
| `src/tools/n8n_bridge.py` | `Layer D: n8n Integration Bridge` | **Needs Refactoring** | Standardize webhook trigger payloads and HMAC signatures for bidirectional n8n workflow communication. |

---

## 3. Unified Authorization Handshake for Voice Sessions

> [!CRITICAL] Mandatory Architectural Gate
> **The Voice Agent MUST NEVER bypass the unified authorization layer.** Real-time voice calls must be authenticated, authorized, and metered under the exact same policies as text chat sessions.

```mermaid
sequenceDiagram
    autonumber
    actor Caller as Inbound Caller (Phone / Browser)
    participant Carrier as Carrier / Gateway (Twilio / Exotel / Caddy)
    participant API as Nexus Control API (server.py)
    participant Auth as Tenant & RBAC Engine
    participant Vault as Credential Vault (AES-256-GCM)
    participant SFU as LiveKit SFU (Port 7880)
    participant Worker as Voice Agent Worker (livekit-agents)
    participant DB as PostgreSQL 16 (Durable RLS)

    Caller->>Carrier: Initiate Voice Call / WebRTC Connection
    Carrier->>API: Inbound Webhook / Token Request with Carrier Signature
    API->>Auth: Validate Ingress Signature & Identify Tenant (Phone Number Mapping)
    Auth-->>API: Validated Tenant Context (tenant_id = tnt_xyz, plan = standard)
    API->>Vault: Retrieve Decrypted Carrier Credentials for tnt_xyz
    Vault-->>API: Decrypted Keys (Twilio Token / Exotel Key)
    API->>DB: Check Recipient Lock & Verify Monthly Budget Ceiling
    DB-->>API: Lock Acquired & Budget Available
    API->>SFU: Create Room ("nexus-vox-<uuid>") & Generate Scoped LiveKit JWT
    API-->>Carrier: Return TwiML Stream / LiveKit Access Token
    Carrier->>SFU: Establish WebRTC / WSS Media Connection
    SFU->>Worker: Dispatch Room Reservation Event
    Note over Worker: Worker receives room metadata containing:<br/>- tenant_id<br/>- agent_id<br/>- session_id
    Worker->>API: Query Agent Manifest & Model Routing Policy
    API-->>Worker: System Prompt, Speech Voice ID, Allowed Tools
    Worker->>SFU: Join Room as Agent Participant & Begin Audio DSP Loop
    Worker->>DB: Record Session Start in telephony_call_sessions
```

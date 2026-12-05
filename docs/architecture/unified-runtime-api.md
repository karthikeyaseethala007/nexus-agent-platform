# Nexus Agent Platform: Unified Agent Runtime API Design
## Channel-Agnostic Inference, Voice Session & Tool Execution Specification

- **Document ID:** `NEXUS-API-001`
- **Phase:** 3A.2 (Architecture Corrections and Infrastructure Design Validation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `consolidated-target-architecture.md`, `multi-tenant-data-model.md`

---

## 1. Architectural Philosophy: One Unified Runtime Engine

A fundamental tenet of the Nexus Agent Platform is that **all communication channels share the exact same reasoning engine**. Whether a request originates from Web Chat, Browser Voice, Telegram, WhatsApp, Twilio PSTN, or Exotel, the input is translated into a standardized **Runtime Context Payload** and processed through the identical Turn Execution Loop.

```
┌────────────────────────────────────────────────────────────────────────┐
│                        INGRESS CHANNELS                                │
│   Web Chat   │   Browser Voice   │   Telegram   │   WhatsApp   │  PSTN     │
└───────┬──────────────┬──────────────────┬──────────────┬──────────────┬┘
        │              │                  │              │              │
        ▼              ▼                  ▼              ▼              ▼
┌────────────────────────────────────────────────────────────────────────┐
│                      CHANNEL ADAPTER LAYER                             │
│   Normalizes payloads into standardized Runtime Interaction Contracts  │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                     UNIFIED AGENT RUNTIME ENGINE                       │
│  1. Authenticate Principal & Tenant Authorization                     │
│  2. Resolve Declarative Agent Manifest & Active Version                │
│  3. Assemble Context (Sliding History + pgvector Semantic Memory + RAG)│
│  4. Central Model Manager Inference (Logical Aliases & Fallbacks)      │
│  5. Sandboxed MCP Tool Execution / HITL Cryptographic Approval Gate    │
│  6. Stream Response Tokens / Emit Synthesized Voice Audio              │
│  7. Durable Persistence (PostgreSQL 16) & Cost Metering Ledger         │
└────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Standardized API Endpoints & Contracts

### 2.1 Interactive Conversational Chat (`POST /api/v1/runtime/chat`)
Used by Web Chat, Telegram, WhatsApp, and API integrations. Supports both JSON response and Server-Sent Events (SSE) token streaming.

#### Request Schema:
```json
{
  "agent_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "conversation_id": "c1a2b3c4-d5e6-7890-abcd-ef1234567890",
  "channel": "web_chat",
  "message": {
    "role": "user",
    "content": "Can you check our project budget and summarize recent expenses?"
  },
  "stream": true,
  "client_metadata": {
    "client_tz": "America/New_York",
    "locale": "en-US"
  }
}
```

#### Streaming SSE Event Sequence:
1. `event: session_start` $\rightarrow$ Emits session ID, resolved agent version, and model alias.
2. `event: context_retrieved` $\rightarrow$ Emits memory recall count and RAG document citations.
3. `event: token` $\rightarrow$ Incremental text chunk (`{"delta": "The current"}`).
4. `event: tool_call_started` $\rightarrow$ Emits tool name and parameters when an MCP tool is triggered (`{"tool": "query_budget_mcp", "params": {"quarter": "Q4"}}`).
5. `event: tool_call_completed` $\rightarrow$ Emits tool execution duration and sanitized result.
6. `event: message_completed` $\rightarrow$ Emits full text, exact token usage, financial cost, and message UUID.

---

### 2.2 Real-Time Voice Session Initiation (`POST /api/v1/runtime/voice/session`)
Used by Browser WebRTC and PSTN Telephony gateways to provision a LiveKit room, claim an agent worker, and issue scoped access tokens.

#### Request Schema:
```json
{
  "agent_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "channel": "browser_voice",
  "caller_identifier": "+15551234567",
  "session_type": "inbound",
  "voice_preferences": {
    "stt_provider": "deepgram",
    "tts_provider": "cartesia",
    "voice_id": "sonic-english-conversational-01"
  }
}
```

#### Response Schema:
```json
{
  "session_id": "vox_8a7b6c5d4e3f2a1b",
  "livekit_url": "wss://media.nexusagent.io",
  "livekit_room": "nexus-vox-8a7b6c5d4e3f2a1b",
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_ttl_seconds": 300,
  "agent_assigned": {
    "agent_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
    "name": "Customer Support Specialist",
    "version": "1.0.0"
  }
}
```

---

### 2.3 Background & Browser Task Dispatch (`POST /api/v1/runtime/tasks`)
Dispatches asynchronous background jobs (document processing, web scraping, multi-step agent plans) to Layer C worker pools.

#### Request Schema:
```json
{
  "agent_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "task_type": "browser_automation",
  "priority": "normal",
  "payload": {
    "action": "navigate_and_extract",
    "url": "https://partner-portal.internal/reports",
    "extraction_schema": {
      "table": "monthly_sales",
      "fields": ["date", "units", "revenue"]
    }
  },
  "timeout_seconds": 300,
  "webhook_completion_url": "https://api.nexusagent.io/api/v1/integrations/n8n/webhook"
}
```

#### Response Schema:
```json
{
  "task_id": "tsk_1122334455667788",
  "status": "QUEUED",
  "estimated_start_time": "2026-11-22T17:50:00Z",
  "poll_url": "/api/v1/runtime/tasks/tsk_1122334455667788"
}
```

---

### 2.4 Human-in-the-Loop Approval Sign-Off (`POST /api/v1/runtime/approvals/{approval_id}/sign`)
Cryptographic approval endpoint enabling humans to authorize suspended high-risk agent actions.

#### Request Schema:
```json
{
  "approval_id": "appr_9988776655443322",
  "decision": "APPROVED",
  "signature_token": "hmac_sha256_or_ed25519_signed_string_here",
  "reviewer_notes": "Reviewed transaction details; budget verified."
}
```

#### Response Schema:
```json
{
  "approval_id": "appr_9988776655443322",
  "status": "RESUMED",
  "executed_action": "dispatch_financial_transfer",
  "timestamp": "2026-11-22T17:50:05Z"
}
```

---

## 3. The 7-Step Turn Execution Loop

Every user interaction across any channel traverses a strictly governed lifecycle:

```mermaid
sequenceDiagram
    autonumber
    actor User as User / Carrier
    participant Gateway as Channel Gateway (Caddy)
    participant Runtime as Unified Runtime API
    participant Auth as Tenant & RBAC Engine
    participant Context as Memory & RAG Service
    participant MM as Central Model Manager
    participant Sandbox as MCP / Tool Runner
    participant DB as PostgreSQL 16 (Durable)

    User->>Gateway: Inbound Message / Voice Turn
    Gateway->>Runtime: Standardized Ingress Payload
    Runtime->>Auth: Validate JWT / Webhook Signature & Assert Tenant
    Auth-->>Runtime: Validated Tenant Context (tid, user_id, role)
    Runtime->>Context: Query Working Memory & pgvector Embeddings
    Context-->>Runtime: Top-K Semantic Memories + Active Prompt Context
    Runtime->>MM: Request Inference (Prompt, Model Alias, Tool Specs)
    MM->>MM: Dynamic Alias Resolution & Fallback Cascade
    MM-->>Runtime: Assistant Generation (Tool Invocation Requested)
    alt High-Risk Action Gate
        Runtime->>User: Request Cryptographic Human Approval
        User-->>Runtime: Signed Approval Token Received
    end
    Runtime->>Sandbox: Execute Tool in Ephemeral Container (No Net/Dropped Caps)
    Sandbox-->>Runtime: Structured Tool Output
    Runtime->>MM: Synthesize Final Conversational Turn
    MM-->>Runtime: Final Response Text / Audio Chunks
    Runtime->>DB: Persist Message, Update Session, Record Cost in Ledger
    Runtime-->>User: Deliver Response (SSE Tokens, WSS Audio, or Webhook JSON)
```

---

## 4. Error Handling, Rate Limiting & Timeouts

| Error Code | HTTP Status | Description | Client Action / Mitigation |
| :--- | :---: | :--- | :--- |
| `ERR_TENANT_MISMATCH` | **403** | Client requested a resource outside authenticated tenant context. | Reject immediately; log potential intrusion event. |
| `ERR_RATE_LIMIT_EXCEEDED` | **429** | Ingress rate limit exceeded (e.g. > 10 req/s or > 1 CPS carrier dial). | Exponential backoff using `Retry-After` header. |
| `ERR_BUDGET_CEILING_REACHED` | **402** | Tenant has exhausted monthly financial budget ceiling. | Prompt tenant owner to raise ceiling in dashboard. |
| `ERR_TOOL_APPROVAL_REQUIRED` | **409** | Action requires out-of-band human cryptographic signature. | Present approval card to authorized operator. |
| `ERR_PROVIDER_CASCADE_FAILED` | **503** | Primary and secondary AI provider endpoints failed (5xx/429). | Return graceful localized degradation message. |
| `ERR_SESSION_TIMEOUT` | **504** | Inference or tool execution exceeded hard deadline (30s HTTP / 15s Voice). | Terminate task, release locks, and quarantine state. |

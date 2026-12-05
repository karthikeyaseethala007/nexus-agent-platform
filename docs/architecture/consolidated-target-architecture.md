# Nexus Agent Platform: Consolidated Target Architecture
## Five-Layer Unified Architecture for Multi-Tenant Personal & Business Operations

- **Document ID:** `NEXUS-ARCH-001`
- **Phase:** 3A.2 (Architecture Corrections and Infrastructure Design Validation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `multi-tenant-data-model.md`, `unified-runtime-api.md`, `tenant-isolation-rbac.md`

---

## 1. Executive Summary & Project Direction

The **Nexus Agent Platform** is an enterprise-grade, multi-tenant AI Agent Platform designed from the ground up to support both **personal users** and **business organizations** under a single, unified codebase and runtime architecture.

### Foundational Principles:
1. **One Unified Agent Runtime:** All communication channels (Web Chat, Browser Voice, Telegram, WhatsApp, Twilio, and Exotel) route into a single, centralized Agent Runtime engine. Channel-specific reasoning implementations are strictly prohibited.
2. **Multi-Tenancy from Day One:** The platform enforces strict multi-tenant isolation across compute, storage, memory, and tools, supporting single-user personal tenants and complex multi-user business organizations within the exact same data model.
3. **Voice as a First-Class Citizen:** Real-time telephony and WebRTC voice are native platform capabilities orchestrated via LiveKit SFU and specialized Voice Workers, while remaining decoupled from asynchronous workflow execution.
4. **Symbiotic Orchestration:** **n8n Community Edition** functions as the central workflow orchestration spine for deterministic logic, long-running business processes, and human approvals, while the **Nexus Agent Runtime** executes non-deterministic reasoning, intent decomposition, and sandboxed tool dispatch.
5. **Standardized Tool Integration:** All external tools and capabilities are bound using the **Model Context Protocol (MCP)**, providing cryptographic privilege gating and sandbox isolation.
6. **Durable Persistence & Transient Caching:** **PostgreSQL 16 with pgvector** serves as the authoritative, durable foundation for relational entities, audit logs, transcripts, and semantic memory. **Redis 7** is used strictly for temporary coordination, rate limiting, and ephemeral caching; it is never authoritative for durable session state.

---

## 2. The Five Logical Architectural Layers

The target architecture is decomposed into five strictly bounded logical tiers:

```mermaid
flowchart TD
    subgraph LayerB ["Layer B: Communication Layer (Ingress Gateways)"]
        WC["Web Chat Client (WSS / REST)"]
        BV["Browser Voice (WebRTC Opus)"]
        TG["Telegram Bot API (Webhook)"]
        WA["WhatsApp Cloud API (Webhook)"]
        TW["Twilio Voice Gateway (WSS Media Stream)"]
        EX["Exotel Voice AI (AgentStream WSS)"]
    end

    subgraph LayerA ["Layer A: Control Plane (Core Management & Governance)"]
        CADDY["Caddy Edge Reverse Proxy (TLS 1.3 / Ingress Rate Limit)"]
        API["Nexus Control API (FastAPI / Pydantic)"]
        AUTH["Identity & Authentication (JWT / Session / RBAC)"]
        TENANT["Tenant & Organization Manager"]
        REGISTRY["Agent Registry & Versioning Engine"]
        VAULT["Encrypted Credential Vault (AES-256-GCM)"]
        METER["Usage & Financial Cost Accounting Ledger"]
        DASH["Nexus Operator & User Dashboard Backend"]
    end

    subgraph LayerD ["Layer D: Platform Services"]
        MM["Central AI Model Manager (Routing & Cascades)"]
        MEM["Memory Service (pgvector Semantic Search)"]
        KNOW["Knowledge Service (RAG & Chunking)"]
        MCP_HUB["MCP Tool Hub & Sandbox Dispatcher"]
        N8N_INT["n8n Integration Service (Webhook & Event Bridge)"]
        POLICY["Approval & Security Policy Engine (HITL Gate)"]
        OBS["Audit, Tracing & Telemetry Service"]
    end

    subgraph LayerC ["Layer C: Execution & Media Layer (Independent Worker Pools)"]
        LK_SFU["LiveKit SFU (WebRTC Audio & Video Switching)"]
        VG["Voice Gateway Bridge (Audio Codec Resampling)"]
        VW["Voice Agent Workers (Silero VAD / DSP / Turn Detection)"]
        BW["Browser Automation Workers (Playwright / Ephemeral Chromium)"]
        BG["Background Execution Workers (Document Ingestion & Async Batch)"]
        N8N_CORE["n8n Community Edition Engine (Workflow Spine)"]
    end

    subgraph LayerE ["Layer E: Data & Persistence Layer"]
        PG[("PostgreSQL 16 + pgvector (Primary Durable Database)")]
        REDIS[("Redis 7 (Coordination, Rate Limiting & Ephemeral Cache)")]
        OBJ[("S3-Compatible Object Storage (Recordings & Artifacts)")]
        PROM["Prometheus Metrics & OpenTelemetry Collector"]
        LOGS["Centralized Immutable Audit & Event Logs"]
    end

    %% Ingress routing to Control Plane and LiveKit
    WC -->|TLS 1.3| CADDY
    BV -->|WebRTC UDP :50000-50020| LK_SFU
    TG -->|HTTPS Webhook| CADDY
    WA -->|HTTPS Webhook| CADDY
    TW -->|WSS Media Stream| CADDY
    EX -->|WSS AgentStream| CADDY

    CADDY --> API
    CADDY --> LK_SFU

    %% Control Plane Internal Connections
    API <--> AUTH
    API <--> TENANT
    API <--> REGISTRY
    API <--> VAULT
    API <--> METER
    API <--> DASH

    %% Unified Routing into Platform Services
    API <--> MM
    API <--> MEM
    API <--> KNOW
    API <--> MCP_HUB
    API <--> N8N_INT
    API <--> POLICY

    %% Execution Layer Dispatch
    LK_SFU <--> VG
    VG <--> VW
    VW <--> MM
    VW <--> MEM
    VW <--> MCP_HUB
    
    API -->|Dispatch Job| BG
    API -->|Dispatch Job| BW
    N8N_INT <--> N8N_CORE
    N8N_CORE <-->|Workflow Trigger| API

    %% Persistence Layer Connections
    API --> PG
    MEM --> PG
    KNOW --> PG
    METER --> PG
    AUTH --> PG
    TENANT --> PG
    REGISTRY --> PG
    VAULT --> PG
    
    VW -->|Acquire Lock / Log Call| PG
    BG -->|Batch State| PG
    
    API <--> REDIS
    VW <--> REDIS
    LK_SFU <--> REDIS
    
    VW -.->|WAV Recordings| OBJ
    BW -.->|Screenshots / Traces| OBJ
    
    API --> PROM
    VW --> PROM
    LK_SFU --> PROM
    API --> LOGS
```

---

## 3. Layer-by-Layer Subsystem Specifications

### 3.1 Layer A: Control Plane
The Control Plane is the authoritative administrative and identity backbone of the platform.
- **Nexus API:** High-performance asynchronous REST and WebSocket API implemented in Python (FastAPI). It enforces all platform contracts, request schemas, and routing logic.
- **Authentication & Identity:** Issues and validates cryptographically signed JWT tokens (Ed25519 or HS256). Maps authenticated principals to specific user accounts and tenant memberships.
- **Tenant Management:** Governs the lifecycle of Personal and Business tenants, organization hierarchies, user invitations, and billing subscription tiers.
- **RBAC & Authorization Engine:** Enforces fine-grained Role-Based Access Control (`platform_admin`, `tenant_owner`, `tenant_admin`, `agent_operator`, `auditor`, `end_user`).
- **Agent Registry & Versioning:** Stores declarative agent definitions (system prompts, temperature, model alias, allowed tool manifests, delegation depth constraints) with immutable semantic versioning (`v1.0.0`).
- **Unified Agent Runtime APIs:** Standardized endpoints (`/api/v1/runtime/chat`, `/api/v1/runtime/voice/session`, `/api/v1/runtime/task`) ensuring all communication channels interact with the exact same reasoning logic.
- **Model Manager:** Translates logical capability aliases (`tier_main_agent`, `tier_reasoning`, `tier_escalation`, `tier_fast_economical`, `tier_alt_reasoning`, `tier_alt_economical`, `tier_embedding`) into concrete model endpoints across OpenAI (`gpt-6.1-sol`, `gpt-6-astra`, `gpt-6-luna`), Anthropic (`claude-opus-5`, `claude-sonnet-5`, `claude-haiku-4-5-20251001`), Moonshot (`kimi-k3`), and Alibaba (`qwen3.8-flash`, `qwen3.8-max`, `qwen3.8-27b`). Orchestrates dynamic capability-based routing, runtime reasoning-effort control, automated exponential backoff fallbacks, tenant data residency restrictions, duplicate tool execution prevention, and real-time cost calculation in `usage_ledger`.
- **Credential Management (Vault):** Secures carrier tokens, API keys, and database passwords at rest using **AES-256-GCM** authenticated envelope encryption with tenant-specific key derivation.
- **Usage & Cost Accounting:** Real-time metered ledger recording token counts, carrier seconds, and storage consumption per tenant, per user, and per agent.
- **Memory & Knowledge APIs:** Semantic ingestion and vector retrieval endpoints exposing hybrid search (dense embeddings + BM25 full-text).
- **MCP Authorization:** Validates whether an agent has been granted explicit permission to invoke a requested MCP server or tool.
- **Dashboard Backend:** Powers operational metrics, user management, call inspection, and human approval interfaces.
- **Audit & Observability:** Immutably records all administrative actions, policy modifications, and execution events.

### 3.2 Layer B: Communication Layer
The Communication Layer terminates external client channels and translates diverse protocols into the unified platform event model:
- **Web Chat:** Browser and mobile chat clients connecting via authenticated WebSocket or HTTP/2 streaming.
- **Browser Voice:** WebRTC audio streams connecting directly to the LiveKit SFU for low-latency (< 300 ms) conversational speech.
- **Telegram Gateway:** Webhook listener validating Telegram bot token signatures, mapping Telegram chat IDs to authenticated user sessions.
- **WhatsApp Business Cloud API:** Ingests meta webhooks, verifies HMAC-SHA256 signatures, manages 24-hour conversational customer service windows, and streams media.
- **Twilio Voice Gateway:** Terminates PSTN telephone calls via bidirectional WebSockets using **Twilio Media Streams** (8 kHz $\mu$-law audio frames) with `X-Twilio-Signature` verification.
- **Exotel Voice Gateway:** Integrates domestic Indian enterprise calling via Exotel's documented **Voicebot Applet with AgentStream WSS** and regional SIP gateways with TRAI DLT regulatory compliance.

### 3.3 Layer C: Execution and Media Layer
The Execution Layer isolates CPU-intensive and real-time workloads from the Control Plane:
- **LiveKit SFU (Selective Forwarding Unit):** Dedicated Go-based media server handling WebRTC signaling (TCP 7880), DTLS-SRTP media packet routing (UDP 50000–50020), and ICE candidate negotiation.
- **Voice Gateway & Workers:** Python asyncio worker pool built on the official `livekit-agents` SDK. Performs polyphase sinc audio resampling (8 kHz $\leftrightarrow$ 16/24 kHz), local neural Voice Activity Detection (Silero VAD ONNX), conversational turn endpointing, and instant barge-in playback cancellation.
- **Background Execution Workers:** Scalable worker pool consuming asynchronous batch tasks (PDF document parsing, semantic chunking, vector embedding generation, periodic data synchronization) via PostgreSQL-backed queues.
- **Browser Automation Workers (`nexus-browser-runner`):** Sandboxed, unprivileged Playwright/Chromium instances executing web navigation, DOM extraction, and synthetic interaction in ephemeral containers (`UID 10001:10001`, `read_only: true`).
- **n8n Community Edition Engine:** Deterministic workflow execution engine managing enterprise integrations, scheduled cron jobs, CRM syncs, and Slack/Email notification routing.

### 3.4 Layer D: Platform Services
Cross-cutting shared services supporting the Agent Runtime:
- **Model Manager:** Unified provider-independent model abstraction with specialized adapters (OpenAI, Anthropic, Moonshot, Alibaba DashScope). Features per-agent model configuration, per-task dynamic routing (enforcing low-latency models on voice turns targeting p50 TTFT < 220 ms and decoupled asynchronous reasoning for complex tasks), runtime `reasoning_effort` adjustment, streaming, strict JSON schema structured outputs, tool/function calling, duplicate tool execution prevention, tenant provider allowlists/denylists, envelope-encrypted credential retrieval, and versioned pricing metadata.
- **Memory Service:** Ephemeral working memory (sliding window conversation history) combined with long-term episodic and semantic memory retrieved via vector similarity search.
- **Knowledge Service:** Document ingestion, text extraction, semantic chunking, and metadata tagging powering Retrieval-Augmented Generation (RAG).
- **MCP Tool Hub:** Registry of available Model Context Protocol servers. Enforces schema validation, capability matching, and containerized tool execution.
- **n8n Integration Service:** Bidirectional HTTP/webhook bridge allowing n8n workflows to invoke agent capabilities, and agent reasoning loops to trigger complex n8n workflows.
- **Approval & Policy Engine (Human-in-the-Loop Gate):** Cryptographic sign-off system halting autonomous agent execution at high-risk gates (e.g., external email dispatch, financial operations, production database alters) until an authorized human signs an HMAC/Ed25519 token.
- **Audit & Observability:** OpenTelemetry-compliant distributed tracing spanning webhooks, agent turns, tool invocations, and database transactions.

### 3.5 Layer E: Data and Persistence Layer
- **PostgreSQL 16:** The primary relational, ACID-compliant data foundation storing user accounts, tenants, agent configurations, call sessions, idempotency records, and audit logs.
- **`pgvector` Extension:** Integrated vector storage supporting HNSW and IVFFlat indexing for high-dimensional text embeddings (768 or 1,536 dimensions).
- **Redis 7:** Non-authoritative, ephemeral in-memory cache used exclusively for distributed lock coordination (`SET ... NX EX`), recipient dialing locks, token bucket rate limiters, and LiveKit worker presence.
- **Object Storage (S3 / Cloudflare R2 / MinIO):** Encrypted object store for dual-channel audio recordings, generated documents, browser screenshots, and database backup archives.
- **Prometheus & Observability Logs:** Metrics storage scraping `/metrics` endpoints across all containers, coupled with structured JSON application logging.

---

## 4. Trust Boundaries & Network Path Isolation

```mermaid
graph LR
    subgraph TB0 ["Trust Boundary 0: Public Perimeter"]
        PubInternet["Public Internet & Carriers"]
    end

    subgraph TB1 ["Trust Boundary 1: Edge Proxy"]
        CaddyProxy["Caddy TLS 1.3 Proxy"]
    end

    subgraph TB2 ["Trust Boundary 2: Application Services"]
        ControlAPI["Control API"]
        LK_Media["LiveKit SFU"]
        WorkerPool["Worker Pools"]
    end

    subgraph TB3 ["Trust Boundary 3: Tool Sandboxes"]
        MCP_Box["Ephemeral Tool Runner (No Net)"]
        Browser_Box["Browser Sandbox (Filtered Egress)"]
    end

    subgraph TB4 ["Trust Boundary 4: Data Layer (Isolated)"]
        DB[(PostgreSQL 16)]
        Cache[(Redis 7)]
    end

    PubInternet -->|HTTPS / WSS / UDP| CaddyProxy
    PubInternet -->|WebRTC UDP Media| LK_Media
    CaddyProxy -->|Reverse Proxy| ControlAPI
    CaddyProxy -->|Signaling Proxy| LK_Media

    ControlAPI <--> WorkerPool
    LK_Media <--> WorkerPool

    WorkerPool -->|Job Spawn| MCP_Box
    WorkerPool -->|Job Spawn| Browser_Box

    ControlAPI -->|Loopback / WireGuard| DB
    ControlAPI -->|Loopback / WireGuard| Cache
    WorkerPool -->|WireGuard 10.10.0.1| DB
    WorkerPool -->|WireGuard 10.10.0.1| Cache

    MCP_Box -.->|BLOCKED| DB
    Browser_Box -.->|BLOCKED| DB
    Browser_Box -.->|BLOCKED 169.254.169.254| PubInternet
```

### Trust Boundary Rules:
1. **Perimeter Ingress (TB0 $\rightarrow$ TB1):** All HTTP/WSS traffic terminates at Caddy. Direct public access to PostgreSQL, Redis, or internal microservices is physically blocked at the firewall.
2. **Media Gateway (TB0 $\rightarrow$ TB2):** WebRTC media packets pass directly to LiveKit SFU over dedicated UDP ports (`50000-50020`), authenticated by short-lived cryptographic JWTs.
3. **Internal Core (TB2 $\rightarrow$ TB4):** Control plane and worker nodes communicate with PostgreSQL and Redis strictly over loopback (`127.0.0.1`) or an encrypted point-to-point **WireGuard tunnel (`10.10.0.0/24`)**.
4. **Sandboxed Tools (TB2 $\rightarrow$ TB3):** MCP and browser sandboxes run as unprivileged users (`UID 10001:10001`), with `read_only: true` root filesystems and dropped capabilities (`cap_drop: [ALL]`). They have zero network access to the database or internal services, and outbound requests to the cloud metadata service (`169.254.169.254`) are dropped.

# System Design & Technical Specifications — Nexus Agent Platform

## 1. Component Responsibility Matrix & Day-1 Resource Allocation

The Nexus Agent Platform is engineered for an **Ubuntu Server 24.04 LTS (ARM64)** environment running on an **Oracle Cloud Always Free Ampere A1 instance (2 OCPU, up to 12 GB RAM, 50 GB NVMe)**.

To ensure stability under this constrained physical footprint:
- We distinguish **Guaranteed Baseline CPU Capacity** (steady-state baseline reservation across the 2.0 physical OCPUs) from **Container CPU Burst Limits** (cgroups ceilings that allow short burst processing during spikes).
- We maintain a **minimal Day-1 architecture**, deferring heavy background services until justified by operational requirements.
- We allocate a conservative **3.9 GB to 5.4 GB of unallocated RAM headroom** for OS page cache, database query buffers, and workload bursts.

### 1.1 Resource Allocation Table

| Component | Status | Baseline OCPU (Guaranteed) | Burst OCPU Limit (cgroups) | Baseline RAM (Reserved) | RAM Limit (cgroups) | Isolation & Security Boundary |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Ingress Proxy (Caddy / Cloudflare)** | **Day-1 Core** | 0.05 | 0.25 | 32 MB | 128 MB | Public perimeter; drops unapproved ports and invalid TLS. |
| **Orchestration Spine (n8n CE)** | **Day-1 Core** | 0.40 | 1.00 | 768 MB | 1,536 MB | Internal Docker network; webhooks authenticated via secret tokens. |
| **Primary Database (PostgreSQL 16 + pgvector)** | **Day-1 Core** | 0.35 | 1.00 | 1,024 MB | 2,560 MB | Internal network only; no host port publication; unprivileged user. |
| **Nexus Core Service (Model Manager + Memory Adapter)** | **Day-1 Core** | 0.20 | 0.50 | 256 MB | 512 MB | Internal network; communicates with providers via outbound HTTPS. |
| **MCP Tool Runner Sandbox** | **Day-1 Core** | 0.15 | 0.50 | 128 MB | 512 MB | Unprivileged container; read-only rootfs; zero network unless whitelisted. |
| **Host OS, Kernel & Docker Engine** | **Host Base** | 0.25 | 0.50 | 1,500 MB | 2,048 MB | Host firewall (UFW), SSH key authentication, non-root daemons. |
| **Unallocated Headroom / Idle Buffer** | **Buffer** | **0.60** | — | **~4,000 MB - 5,400 MB** | — | Preserved for OS disk cache, file I/O buffers, and spike absorption. |
| **PHYSICAL TOTAL** | — | **2.00 OCPU** | *(Oversubscribed burst)* | **~3.7 GB (Base Active)** | **~7.3 GB (Max Caps)** | **12.0 GB Physical Limit (+ 4 GB NVMe Swap)** |

### 1.2 Day-1 Minimal Stack vs. Deferred Scale Services

To prevent premature complexity and avoid resource exhaustion on the 2 OCPU / 12 GB RAM server:

1. **Active Day-1 Core Services (Phase 2 Baseline):**
   - **Caddy v2** (or Cloudflare Tunnel): Edge TLS termination and reverse proxying.
   - **n8n Community Edition**: Primary workflow graph execution, scheduling, and webhook intake.
   - **PostgreSQL 16 with `pgvector`**: Unified relational and vector persistence.
   - **Nexus Core Adapter (FastAPI)**: Model Manager routing logic, fallback cascade, and memory query adapter.
   - *Total Day-1 steady-state footprint:* **~3.7 GB RAM active, ~0.8 OCPU base utilization**.

2. **Deferred Services (To be introduced only when justified):**
   - **Redis (Cache & Message Queue):** *Deferred.* In Day-1, n8n and PostgreSQL handle all scheduling and persistence. Redis will be introduced only if concurrent webhook volume creates database connection bottlenecks.
   - **Local Ollama Inference:** *Deferred / Experimental.* Local LLM inference on 2 OCPU ARM64 without discrete GPU creates extreme CPU saturation and memory contention. Cloud-hosted AI APIs are used exclusively for initial operations.
   - **Standalone Web Dashboard UI:** *Deferred to Phase 7.* Platform operators will manage workflows and inspect execution logs directly through n8n's native web interface and database views during initial phases.
   - **Voice & PSTN Telephony Gateway:** *Deferred to Phase 4.* Text communication channels (Telegram, WhatsApp) will be deployed and validated first before integrating telephony providers (Twilio/Exotel) and audio streaming.

---

## 2. Ingress & Execution Data-Flow Architecture

```mermaid
sequenceDiagram
    autonumber
    actor User as User (Telegram / WhatsApp)
    participant Edge as Edge Ingress (Caddy / Cloudflare)
    participant n8n as n8n Orchestrator
    participant Reg as Agent Registry (Config/DB)
    participant Mem as Memory Service (pgvector)
    participant MM as AI Model Manager
    participant MCP as MCP Tool Runner (Sandbox)
    participant Provider as External AI Provider API

    User->>Edge: Inbound Message / Webhook Event
    Edge->>Edge: Verify Signature (HMAC) & Enforce Rate Limits
    Edge->>n8n: Forward Validated Payload to Webhook
    n8n->>Reg: Resolve Active Agent Persona & Constraints
    Reg-->>n8n: Agent Configuration (Prompt, Allowed Tools, Model Alias)
    n8n->>Mem: Query Session History & Context Vectors
    Mem-->>n8n: Filtered Context Records + Session Memory
    n8n->>MM: Request Inference (Task Type, Prompt, Tool Specs)
    MM->>MM: Resolve Logical Model Alias & Verify Quota
    MM->>Provider: Send API Request (HTTPS Outbound)
    alt Primary Provider Timeout or 429/5xx Error
        MM->>Provider: Cascade to Secondary Fallback Model
    end
    Provider-->>MM: Inference Response (Tool Invocation Requested)
    MM-->>n8n: Return Tool Invocation Schema
    n8n->>MCP: Validate Whitelist & Dispatch Execution
    MCP->>MCP: Run in Ephemeral Sandboxed Container
    MCP-->>n8n: Structured Execution Result
    n8n->>MM: Send Tool Output for Final Synthesis
    MM->>Provider: Generate Final User Response
    Provider-->>MM: Synthesized Text Payload
    MM-->>n8n: Return Response Payload
    n8n->>Mem: Persist Interaction & Vector Embeddings
    n8n->>Edge: Send Response Payload
    Edge->>User: Deliver Message to User Channel
```

---

## 3. AI Model Manager: Logical Alias Architecture & Routing

To avoid fragile hardcoding of static model snapshot names, the AI Model Manager implements a **Logical Capability Alias Architecture**.

```mermaid
graph TD
    REQ["Inference Request\n(Target Alias, Task Type, Prompt, Tools)"]
    ALIAS{"Logical Alias Resolver"}
    
    subgraph LogicalAliases ["Configurable Logical Tiers"]
        REASON["tier_reasoning\n(Complex Logic, Architecture, Code)"]
        FAST["tier_fast_chat\n(Conversational, Classification, Triage)"]
        OPEN["tier_open_weights\n(Uncensored, Open Models)"]
        EMBED["tier_embedding\n(Semantic Vector Embeddings)"]
    end
    
    subgraph ProviderAdapters ["Dynamic Provider Adapters"]
        OAI["OpenAI Client\n(e.g., gpt-4o family)"]
        ANT["Anthropic Client\n(e.g., claude-3-5 family)"]
        GEM["Google Gemini Client\n(e.g., gemini-1.5 family)"]
        OR["OpenRouter Client\n(e.g., llama-3.3 family)"]
    end

    REQ --> ALIAS
    ALIAS --> REASON
    ALIAS --> FAST
    ALIAS --> OPEN
    ALIAS --> EMBED

    REASON --> CASCADE["Fallback Cascade Engine\n(Primary -> Secondary -> Tertiary)"]
    FAST --> CASCADE
    OPEN --> CASCADE
    EMBED --> CASCADE

    CASCADE --> OAI
    CASCADE --> ANT
    CASCADE --> GEM
    CASCADE --> OR
```

### 3.1 Logical Alias Mapping (Configurable via Environment & Database)

| Logical Alias | Primary Target (Configurable) | Fallback Target 1 | Fallback Target 2 | Target Capabilities |
| :--- | :--- | :--- | :--- | :--- |
| `tier_reasoning` | `anthropic:claude-3-5-sonnet` | `openai:gpt-4o` | `gemini:gemini-1.5-pro` | Deep reasoning, system architecture, structured tool calling. |
| `tier_fast_chat` | `openai:gpt-4o-mini` | `gemini:gemini-1.5-flash` | `openrouter:meta-llama-3.3-70b` | High-throughput dialogue, classification, summarization. |
| `tier_open_weights` | `openrouter:meta-llama-3.3-70b` | `openrouter:deepseek-chat` | Configurable | Open-weights execution, unconstrained task processing. |
| `tier_embedding` | `gemini:text-embedding-004` | `openai:text-embedding-3-small` | Configurable | Vector embedding generation (768 or 1536 dimensions). |

*Note: Specific model IDs in this table are illustrative examples. During Phase 3 implementation, actual model availability, API versions, and pricing tiers will be dynamically verified against provider endpoints upon service startup.*

### 3.2 Dynamic Fallback Cascade
When an inference call fails (HTTP 429 Rate Limit, HTTP 5xx Server Error, or network timeout):
1. **Retry with Exponential Backoff:** Up to 2 retries with randomized jitter (e.g. 250ms, 750ms).
2. **Provider Cascade:** If the primary provider remains unresponsive, the request automatically falls back to the configured secondary provider.
3. **Graceful Degradation:** If all configured providers fail, the system returns a safe, localized error message to the user and logs a diagnostic incident to the Recovery Engine.

### 3.3 Token & Cost Accounting Engine
Every request and response cycle calculates:
- Exact input tokens, output tokens, and cached tokens reported by the provider.
- Estimated financial cost in USD using provider-specific pricing tables stored in PostgreSQL.
- Rolling daily and monthly quota enforcement per user and per agent.

---

## 4. Agent Registry & Modular Architecture

### 4.1 Modularity vs. Workflow Monoliths
Placing 50+ agents into a single n8n workflow leads to unmaintainable JSON graphs, severe memory bloat, and fragile debugging. Nexus enforces **Modular Sub-Workflows**:
- The **Core Router** handles ingress and passes execution to a specific **Agent Sub-Workflow** via n8n's `Execute Sub-Workflow` node.
- Each agent category (Architecture, Development, Security, DevOps, etc.) exists as an isolated sub-workflow definition.

### 4.2 Declarative Agent Specification Schema
Agents are defined declaratively in YAML:

```yaml
agent_id: sec-audit-agent
name: Security Audit Specialist
version: 1.0.0
category: security
description: Audits code changes, dockerfiles, and configurations for vulnerabilities.

model_requirements:
  tier: tier_reasoning
  temperature: 0.1
  max_tokens: 4096

tools:
  allowed_mcp_servers:
    - code-analyzer-mcp
    - dependency-checker-mcp
  forbidden_tools:
    - bash_exec
    - file_write

delegation:
  can_delegate_to:
    - dev-fix-agent
  max_recursion_depth: 2

system_prompt: |
  You are an expert Application Security and Infrastructure Auditor.
  Analyze the provided codebase or configuration against OWASP Top 10,
  CIS benchmarks, and least-privilege standards. Propose concrete remediation.
```

### 4.3 Controlled Delegation Protocol
To prevent infinite agent-to-agent loops:
1. **Hop Count Header:** Every sub-agent call includes an incremented `delegation_depth` counter. If `delegation_depth > MAX_DELEGATION_DEPTH` (default: 3), execution terminates immediately with a depth exceeded exception.
2. **Context Pruning:** When Agent A delegates to Agent B, only the synthesized summary and necessary artifacts are passed, rather than dumping the entire conversational history.

---

## 5. Model Context Protocol (MCP) Integration Layer

The MCP layer decouples tools from specific agent logic.

```mermaid
graph LR
    subgraph Agent ["Agent Workflow"]
        N8N_NODE["n8n MCP Tool Node"]
    end

    subgraph MCP_Gateway ["Nexus MCP Gateway"]
        AUTH_CHK["Permission & Schema Validator"]
        LOG["Execution Auditor"]
        RUNNER["Sandboxed Tool Runner"]
    end

    subgraph Isolation ["Container Sandbox"]
        TOOL_INST["Isolated MCP Server Instance\n(No root, read-only FS, restricted network)"]
    end

    N8N_NODE -->|JSON-RPC Request| AUTH_CHK
    AUTH_CHK -->|Check Whitelist| LOG
    LOG --> RUNNER
    RUNNER --> TOOL_INST
    TOOL_INST -->|JSON-RPC Response| RUNNER
    RUNNER --> N8N_NODE
```

- **Tool Whitelisting:** Agents have zero tool access by default. Every tool must be explicitly enumerated in the agent's YAML specification.
- **Sandboxed Execution:** Tools requiring shell execution or file inspection run in ephemeral, unprivileged Docker containers with strictly defined mounts.
- **Comprehensive Audit Trail:** All tool inputs, execution durations, stdout/stderr streams, and return codes are recorded in `mcp_tool_executions`.

---

## 6. Database Architecture & Vector Memory

PostgreSQL 16 with `pgvector` serves as the central data backbone.

```mermaid
erDiagram
    USERS ||--o{ CONVERSATIONS : initiates
    CONVERSATIONS ||--o{ MESSAGES : contains
    CONVERSATIONS ||--o{ AGENT_EXECUTIONS : triggers
    AGENT_EXECUTIONS ||--o{ TOOL_EXECUTIONS : runs
    AGENT_EXECUTIONS ||--o{ RECOVERY_APPROVALS : may_require
    USERS ||--o{ SEMANTIC_MEMORIES : owns
    SEMANTIC_MEMORIES ||--o{ VECTOR_EMBEDDINGS : has
```

### 6.1 Core Tables & Schemas

1. **`conversations` & `messages`**
   - Stores session metadata, channel identifiers (Telegram chat ID, WhatsApp number), message roles (`user`, `assistant`, `tool`), content, and timestamps.
2. **`agent_executions` & `tool_executions`**
   - Detailed execution telemetry: `execution_id`, `agent_id`, `n8n_execution_id`, `status` (`success`, `failed`, `pending_approval`), `latency_ms`, `tokens_consumed`, `estimated_cost_usd`.
3. **`semantic_memories` & `knowledge_documents`**
   - Long-term memory store using `pgvector`.
   - Includes `embedding vector(768)` (matching Gemini `text-embedding-004`).
   - Indexed via `HNSW` (Hierarchical Navigable Small World) for efficient approximate nearest neighbor retrieval under constrained memory.
4. **`recovery_approvals`**
   - Audit log for automated self-healing proposals: `approval_id`, `incident_id`, `proposed_diff`, `test_results`, `status` (`pending`, `approved`, `rejected`), `reviewed_by`, `reviewed_at`.

---

## 7. Multi-Tier Security Boundary Design

```text
[ Internet / Public Channels ]
              │
══════════════╪══════════════════════════════════════════════════════════
LAYER 0       │ TLS Termination & Perimeter
              ▼
    Cloudflare Tunnel / Caddy Reverse Proxy
    - Drops untracked ports (only 443 permitted)
    - Rate-limiting per client IP / chat identifier
══════════════╪══════════════════════════════════════════════════════════
LAYER 1       │ Ingress Validation
              ▼
    HMAC-SHA256 Signature Verification Middleware
    - Verifies Telegram, WhatsApp, and Twilio cryptographic signatures
    - Rejects unauthenticated webhook calls before reaching n8n
══════════════╪══════════════════════════════════════════════════════════
LAYER 2       │ Orchestration Isolation
              ▼
    n8n Community Edition Container
    - Isolated Docker bridge network
    - Webhook access gated by internal tokens
    - Web UI password and MFA enabled
══════════════╪══════════════════════════════════════════════════════════
LAYER 3       │ Tool Execution Sandbox
              ▼
    MCP Execution Runner
    - Restricted permissions (non-root user, read-only rootfs)
    - Network access blocked unless tool explicitly requires outbound HTTP
══════════════╪══════════════════════════════════════════════════════════
LAYER 4       │ Persistent Storage
              ▼
    PostgreSQL 16 + pgvector
    - Bound to internal Docker network (no host port publication)
    - Encryption at rest for credentials and secrets using pgcrypto / env keys
══════════════╪══════════════════════════════════════════════════════════
LAYER 5       │ Human-in-the-Loop Gatekeeper (Design Specification for Phase 6)
              ▼
    Production Modification Firewall
    - Debugging agents produce pull-request diffs only
    - Production applies require signed approval tokens from authorized operator
```

---

## 8. Cryptographically Verified Human Approval & Recovery Architecture (Phase 6 Design Specification)

> [!IMPORTANT]
> The automated debugging and recovery engine described below is an **architectural design specification scheduled for implementation in Phase 6**. It is **not** currently implemented or operational.

```mermaid
sequenceDiagram
    autonumber
    participant n8n as n8n Workflow Engine
    participant Diag as Diagnostic Agent (Read-Only)
    participant Sand as Synthetic Test Sandbox
    participant Gate as Approval Dispatcher
    actor Op as Human Operator (Admin)
    participant Deploy as Deployment Dispatcher (Privileged)

    n8n->>Diag: Workflow Execution Failure Hook (Stack Trace, Error Payload)
    Diag->>Diag: Analyze Error Context & Draft Candidate Patch
    Diag->>Sand: Execute Candidate Patch against Mocked Inputs
    Sand-->>Diag: Verification Tests Pass
    Diag->>Gate: Submit Patch & Test Proof for Review
    Gate->>Gate: Generate Ephemeral Approval Token (HMAC/Ed25519, TTL 2h)
    Gate->>Op: Dispatch Review Notification (Diff + Secure Approval Link)
    Op->>Gate: Authenticate (MFA) & Submit Cryptographic Sign-Off
    Gate->>Gate: Verify Signature, Check RBAC Role, Log Audit Record
    Gate->>Deploy: Issue Scoped Deployment Command
    Deploy->>n8n: Apply Validated Patch to Workflow / Config
    Deploy->>n8n: Execute Post-Deploy Health Check Probe
    alt Probe Fails
        Deploy->>n8n: Immediate Rollback to Pre-Change Snapshot
    end
```

### 8.1 Approval Identity & Token Generation
- When a failure is diagnosed and a candidate patch is validated in the sandbox, an `incident_id` and structured canonical JSON payload are assembled:
  `canonical_payload = SHA256(incident_id + diff_hash + test_proof_hash + expiration_timestamp)`
- An ephemeral, single-use approval token is generated using HMAC-SHA256 (or Ed25519 signature) signed with the platform operator secret key.
- The token includes a strict Time-to-Live (TTL: default 2 hours) and becomes invalid once used.

### 8.2 Approver Authorization & Role-Based Access Control (RBAC)
- Approvals cannot be submitted anonymously. The approver must authenticate via the operator portal using session JWTs backed by Multi-Factor Authentication (MFA).
- Only operators assigned the `platform_admin` or `workflow_release_approver` role possess authorization to approve production state modifications.

### 8.3 Immutable Audit Logging
- Every approval lifecycle event (issuance, review, approval, rejection, expiration, execution, rollback) is permanently recorded in PostgreSQL table `recovery_approvals`.
- Recorded metadata includes: `approval_id`, `incident_id`, `operator_id`, `operator_ip`, `approver_key_fingerprint`, `action_type`, `diff_hash`, `timestamp`, and `approval_signature`.

### 8.4 Deployment Permissions & Execution Isolation
- The diagnostic agent is strictly unprivileged: it has read-only access to execution error logs and runs exclusively inside an ephemeral sandbox. It has zero deployment credentials.
- Only the **Deployment Dispatcher service** holds credentials to interface with n8n's administrative API or trigger database migrations.
- The dispatcher creates an automated pre-deployment snapshot before applying any patch, guaranteeing immediate zero-downtime rollback if post-deployment health probes fail.

---

## 9. Performance Targets & Required Benchmarks

All performance metrics below are defined as **engineering design targets and assumptions**. They are **not** guarantees and will be formally verified through synthetic benchmarking in subsequent phases.

### 9.1 Design Targets

| Area | Performance Metric | Design Target (Estimate) | Verification Phase |
| :--- | :--- | :--- | :--- |
| **Ingress Webhook** | Intake & HMAC signature verification latency | < 25 ms at p95 | Phase 2 / Phase 4 |
| **Model Manager Proxy** | Routing, fallback check, and token logging overhead | < 20 ms added overhead (excl. LLM latency) | Phase 3 |
| **Vector Similarity Search** | Top-10 semantic memory retrieval over 50,000 embeddings | Target < 75 ms at p95 on 2 OCPU ARM64 | Phase 3 |
| **End-to-End Chat Loop** | Telegram inbound message to outbound reply | Target < 2.5 s (dependent on provider generation) | Phase 4 |
| **Resource Envelope** | Steady-state idle RAM usage on host | Target < 4.5 GB RAM total active | Phase 2 / Phase 7 |

### 9.2 Required Benchmark Suites (Planned)
1. **Vector Indexing & Retrieval Benchmark (Phase 3):** Measure query latency, memory consumption, and recall@10 on 10k, 50k, and 100k vectors using PostgreSQL `pgvector` HNSW indexes on 2 OCPU ARM64.
2. **Concurrent Ingress Throughput Benchmark (Phase 2 & 4):** Measure Caddy -> n8n webhook intake throughput under 25, 50, and 100 concurrent requests to evaluate connection pool saturation and CPU spikes.
3. **Model Manager Resilience Benchmark (Phase 3):** Simulate provider HTTP 429 and 503 error cascades to verify that fallback routing executes within 500 ms without dropping user sessions.
4. **72-Hour Memory Leak & Soak Benchmark (Phase 7):** Continuously execute synthetic agent tasks for 72 hours to verify that n8n Node.js heap and PostgreSQL buffers remain bounded within the 12 GB RAM budget.

---

## 10. Major Technical Risks & Mitigation Strategies

| Risk Identifier | Severity | Likelihood | Technical Mitigation Strategy |
| :--- | :--- | :--- | :--- |
| **TR-01: RAM Contention on ARM64** | High | Medium | Enforce strict Docker memory limits (`cgroups`), configure 4 GB NVMe swap, defer Redis and local Ollama, pin PostgreSQL buffer pools. |
| **TR-02: LLM API Rate Limits & Outages** | High | High | Implement AI Model Manager fallback cascade across diverse providers (Anthropic $\to$ OpenAI $\to$ Gemini $\to$ OpenRouter). |
| **TR-03: Recursive Agent Runaway / Token Bleed** | High | Low | Hardcode `MAX_DELEGATION_DEPTH=3`, enforce per-session token expenditure ceilings, terminate workflows on loop detection. |
| **TR-04: Prompt Injection via Ingress Channels** | Critical | Medium | Sanitize user inputs, isolate system prompts, use structured outputs / function calling schemas, maintain separate user/developer roles. |
| **TR-05: Rogue Tool Execution (MCP)** | Critical | Low | Whitelist allowed tools per agent, enforce container sandboxing without root privileges, require human approval for destructive operations. |
| **TR-06: Oracle Cloud Instance Reclaim** | Medium | Medium | Automated daily off-site encrypted backups of PostgreSQL and n8n volumes to cloud object storage (S3-compatible / Cloudflare R2). |
| **TR-07: Unchecked Auto-Recovery Regression** | Critical | Low | Strict architectural gate requiring cryptographic human approval before applying fixes; automatic snapshot rollback if health check fails. |
| **TR-08: Incompatible ARM64 Docker Images** | Medium | Low | Mandate multi-arch (`linux/arm64`) base images in CI/CD pipelines; pre-validate all images prior to deployment. |

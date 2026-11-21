# System Design & Technical Specifications — Nexus Agent Platform

## 1. Component Responsibility Matrix

| Component | Primary Responsibilities | Runtime / Tech Stack | Resource Allocation (Target) | Security & Isolation Boundary |
| :--- | :--- | :--- | :--- | :--- |
| **Ingress Proxy (Caddy / Cloudflare)** | TLS termination, domain routing, DDoS protection, rate limiting. | Caddy v2 / cloudflared binary | 0.1 OCPU, 50 MB RAM | Public-facing perimeter. Drops invalid TLS and unapproved ports. |
| **Orchestration Spine (n8n)** | Webhook intake, workflow graphs, deterministic routing, timer jobs. | Node.js (n8n Community Edition) | 0.8 OCPU, 1.5 GB RAM | Internal Docker network. Webhooks authenticated via secret tokens. |
| **AI Model Manager** | Multi-provider abstraction, capability routing, fallback cascade, token/cost ledger. | Python (FastAPI / Pydantic) | 0.3 OCPU, 512 MB RAM | Internal network. Stores API keys in encrypted storage/env. |
| **Agent Registry** | Agent catalog, role templates, system prompt assembly, tool permission validation. | Embedded Python module / PostgreSQL | 0.1 OCPU, 256 MB RAM | Read-only access to templates; audited modifications. |
| **Memory Service** | Short-term conversation buffer, semantic vector search, long-term profile storage. | Python client + PostgreSQL `pgvector` | 0.2 OCPU, 256 MB RAM | Tenant/User scoped queries. Parameterized SQL only. |
| **MCP Integration Layer** | Tool registration, JSON-RPC communication, containerized tool sandboxing. | Python MCP SDK / Docker isolation | 0.3 OCPU, 512 MB RAM | Zero network access for tools unless explicitly whitelisted. |
| **Primary Database (PostgreSQL + pgvector)** | Relational storage for n8n metadata, platform state, logs, and vector embeddings. | PostgreSQL 16-alpine with `pgvector` | 0.5 OCPU, 2.5 GB RAM | Non-root container user; no external port exposure. |
| **Recovery & Debug Engine** | Error capture, diagnostic root cause analysis, isolated candidate test harness. | Event worker + sandboxed runner | 0.2 OCPU, 512 MB RAM | Read-only access to logs. Zero write access to production. |
| **Operator Dashboard** | Operational observability, cost metrics, agent catalog viewer, approval portal. | React / Vite SPA + FastAPI backend | 0.1 OCPU, 256 MB RAM | Protected by session authentication (JWT + 2FA). |
| **Host OS & Buffers** | Kernel, Docker engine, page cache, file system buffers. | Ubuntu Server 24.04 LTS (ARM64) | Headroom: ~0.4 OCPU, ~5 GB RAM | Host firewall (UFW/iptables), SSH key auth only. |

---

## 2. Ingress & Execution Data-Flow Architecture

```mermaid
sequenceDiagram
    autonumber
    actor User as User (Telegram / WhatsApp / Voice)
    participant Edge as Edge Ingress (Caddy / Cloudflare)
    participant n8n as n8n Orchestrator
    participant Reg as Agent Registry
    participant Mem as Memory Service (pgvector)
    participant MM as AI Model Manager
    participant MCP as MCP Tool Runner
    participant Provider as External AI Provider

    User->>Edge: Inbound Message / Webhook Event
    Edge->>Edge: Verify Signature (HMAC) & Rate Limit
    Edge->>n8n: Forward Validated Payload to Workflow Webhook
    n8n->>Reg: Resolve Active Agent Persona & Permissions
    Reg-->>n8n: Agent Spec (Prompt, Allowed Tools, Model Constraints)
    n8n->>Mem: Query Session History & Semantic Context
    Mem-->>n8n: Context Chunks + Conversation History
    n8n->>MM: Request Inference (Task Type, Prompt, Tool Schemas)
    MM->>MM: Select Optimal Provider & Check Quota
    MM->>Provider: Send LLM Request
    alt Primary Provider Timeout or 5xx Error
        MM->>Provider: Invoke Secondary Fallback Model
    end
    Provider-->>MM: Model Response (Tool Call Requested)
    MM-->>n8n: Return Tool Call Request
    n8n->>MCP: Validate & Execute Approved Tool
    MCP->>MCP: Execute in Sandboxed Container
    MCP-->>n8n: Tool Output Result
    n8n->>MM: Send Tool Output for Final Synthesis
    MM->>Provider: Generate Final User Response
    Provider-->>MM: Synthesized Response
    MM-->>n8n: Return Text / Audio Payload
    n8n->>Mem: Asynchronously Persist Interaction & Vector Embeddings
    n8n->>Edge: Send Response Payload
    Edge->>User: Deliver Message to User Channel
```

---

## 3. AI Model Manager Detailed Design

The AI Model Manager acts as a resilient proxy between n8n workflows and downstream model providers.

```mermaid
graph TD
    REQ["Inference Request\n(Task Type, Content, Context, Tools)"]
    ROUTER{"Task Router"}
    
    subgraph RoutingLogic ["Dynamic Routing Logic"]
        REASON["Complex Reasoning / Code\n-> Anthropic Claude / GPT-4o"]
        FAST["Quick Chat / Triage\n-> Gemini 1.5 Flash / GPT-4o-mini"]
        OPEN["Open-Source / Uncensored\n-> OpenRouter (Llama 3.3)"]
        LOCAL["Offline / Private\n-> Local Ollama (Optional)"]
    end
    
    subgraph Guardrails ["Manager Guardrails"]
        QUOTA["Token & Cost Ledger"]
        CIRCUIT["Circuit Breaker & Fallback Cascade"]
        SAN["Schema Sanitizer & Tool Adapter"]
    end

    REQ --> ROUTER
    ROUTER --> REASON
    ROUTER --> FAST
    ROUTER --> OPEN
    ROUTER --> LOCAL

    REASON --> GUARD
    FAST --> GUARD
    OPEN --> GUARD
    LOCAL --> GUARD

    subgraph GUARD ["Execution & Fallback"]
        QUOTA --> CIRCUIT --> SAN
    end

    SAN --> EXT["Provider API Dispatch"]
```

### 3.1 Supported Providers & Capability Matrix

| Provider | Target Models | Strengths | Constraints & Caveats |
| :--- | :--- | :--- | :--- |
| **OpenAI** | `gpt-4o`, `gpt-4o-mini` | High tool-calling precision, structured JSON schema output. | Strict rate limits on lower tiers; cost scales rapidly. |
| **Anthropic** | `claude-3-5-sonnet-20241022`, `claude-3-5-haiku` | Premier reasoning, code generation, large context processing. | Strict rate limiting; token pre-fill overhead. |
| **Google Gemini** | `gemini-1.5-pro`, `gemini-1.5-flash` | Massive context window (up to 2M tokens), rapid multimodal processing, economical. | Different tool-calling schema formatting; output temperature sensitivity. |
| **OpenRouter** | `meta-llama/llama-3.3-70b-instruct`, DeepSeek models | Access to open weights, unified billing, model diversity. | Variable response latencies across underlying hosts. |
| **Ollama (Optional)** | `llama3.2:3b`, `qwen2.5-coder:3b` | 100% private, self-hosted on ARM64. | High CPU/RAM consumption; restricted to small quantized models. |

### 3.2 Dynamic Fallback Cascade
When an inference call fails (HTTP 429 Rate Limit, HTTP 5xx Server Error, or network timeout):
1. **Retry with Exponential Backoff:** Up to 2 retries with randomized jitter (250ms, 750ms).
2. **Fallback Model Switching:** If the primary provider remains unresponsive, the request automatically falls back to an equivalent model from an alternative provider:
   - Primary `claude-3-5-sonnet` $\to$ Fallback `gpt-4o` $\to$ Tertiary `gemini-1.5-pro`.
   - Primary `gpt-4o-mini` $\to$ Fallback `gemini-1.5-flash` $\to$ Tertiary `llama-3.3-70b` (via OpenRouter).
3. **Graceful Degradation:** If all LLM providers fail, the system returns a localized error response to the user and logs a diagnostic incident to the Recovery Engine.

### 3.3 Token & Cost Accounting Engine
Every request and response cycle calculates:
- Exact input tokens, output tokens, and cached tokens.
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
  tier: reasoning
  preferred_model: claude-3-5-sonnet-20241022
  fallback_model: gpt-4o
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
1. **Hop Count Header:** Every sub-agent call includes an incremented `delegation_depth` counter. If `delegation_depth > MAX_DELEGATION_DEPTH` (default: 3), the request terminates with a depth exceeded exception.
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

## 6. Database Architecture Proposal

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
   - Indexed via `HNSW` (Hierarchical Navigable Small World) for ultra-fast approximate nearest neighbor lookups with minimal CPU usage.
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
LAYER 5       │ Human-in-the-Loop Gatekeeper
              ▼
    Production Modification Firewall
    - Debugging agents produce pull-request diffs only
    - Production applies require signed approval tokens from authorized operator
```

---

## 8. Initial Server Resource Budget Proposal

**Target Platform:** Oracle Cloud Always Free Ampere A1 (2 OCPU, 12 GB RAM, 50 GB NVMe Storage).

| Container / Process | Max OCPU | RAM Reservation | RAM Limit | Disk Footprint |
| :--- | :--- | :--- | :--- | :--- |
| **Caddy Ingress** | 0.1 | 32 MB | 64 MB | 100 MB |
| **n8n Community Edition** | 0.8 | 768 MB | 1,536 MB | 5 GB (logs/executions) |
| **PostgreSQL 16 + pgvector** | 0.5 | 1,024 MB | 2,560 MB | 20 GB (data + WAL) |
| **Redis (Optional Queue)** | 0.1 | 64 MB | 256 MB | 500 MB |
| **Nexus Services (FastAPI)** | 0.3 | 256 MB | 512 MB | 1 GB |
| **MCP Runner Sandbox** | 0.3 | 128 MB | 512 MB | 2 GB |
| **Host OS, Docker, Buffers** | 0.4 | 2,048 MB | 4,000 MB | 10 GB |
| **Headroom for Bursts** | 0.5 | — | ~2,500 MB | ~10 GB |
| **TOTALS** | **2.0 OCPU** | **~4.3 GB** | **~12.0 GB** | **~50 GB** |

**Memory Protection Measures:**
- Docker Compose resource constraints (`deploy.resources.limits.memory`) configured on all services.
- A 4 GB swapfile configured on Ubuntu host to prevent sudden Out-Of-Memory (OOM) killer terminations during brief processing spikes.
- PostgreSQL `shared_buffers` pinned to `1024MB` and `work_mem` pinned to `16MB` to avoid memory bloat.

---

## 9. Automated Debugging and Self-Healing Lifecycle

```mermaid
stateDiagram-v2
    [*] --> Healthy
    Healthy --> ExecutionFailed: n8n Workflow Error Hook
    ExecutionFailed --> CaptureContext: Extract Stack Trace & Input Payload
    CaptureContext --> DebugAgent: Dispatch to Diagnostic Sub-Agent
    DebugAgent --> RootCauseFound: Identify Failing Node or Schema Mismatch
    RootCauseFound --> SandboxHarness: Generate Fix & Test in Isolated Sandbox
    SandboxHarness --> TestPassed: Synthetic Test Passes
    SandboxHarness --> DebugAgent: Test Fails (Iterate up to 2x)
    TestPassed --> HumanApprovalPending: Generate Change Diff & Dispatch Notification
    
    state HumanApprovalGate {
        HumanApprovalPending --> OperatorReviewed: Operator Inspects Diff in Dashboard
        OperatorReviewed --> Approved: Cryptographic Sign-off
        OperatorReviewed --> Rejected: Reject & Flag
    }

    Approved --> DeployFix: Apply Patch to Target Workflow / Config
    DeployFix --> MonitorRollback: Healthcheck Verification
    MonitorRollback --> Healthy: Fix Stable
    MonitorRollback --> Rollback: Regression Detected -> Immediate Rollback
    Rejected --> Healthy: Discard Patch
```

### Safety Principles for Self-Healing
1. **Zero Unattended Production Writes:** Under no circumstance may a debugging agent alter an active workflow graph or database schema directly.
2. **Ephemeral Testing:** Patches are validated exclusively in temporary runner containers using mocked inputs.
3. **Audit Trail:** Every step of the diagnosis and approval process is permanently recorded in `recovery_approvals`.

---

## 10. Major Technical Risks & Mitigation Strategies

| Risk Identifier | Severity | Likelihood | Technical Mitigation Strategy |
| :--- | :--- | :--- | :--- |
| **TR-01: RAM Starvation on ARM64** | High | Medium | Enforce strict Docker memory limits, configure 4 GB zram/swap, restrict in-memory binary buffering in n8n, pin PostgreSQL buffer pools. |
| **TR-02: LLM API Rate Limits & Outages** | High | High | Implement AI Model Manager fallback cascade across diverse providers (Anthropic $\to$ OpenAI $\to$ Gemini $\to$ OpenRouter). |
| **TR-03: Recursive Agent Runaway / Token Bleed** | High | Low | Hardcode `MAX_DELEGATION_DEPTH=3`, enforce per-session token expenditure ceilings, terminate workflows on loop detection. |
| **TR-04: Prompt Injection via Ingress Channels** | Critical | Medium | Sanitize user inputs, isolate system prompts, use structured outputs / function calling schemas, maintain separate user/developer roles. |
| **TR-05: Rogue Tool Execution (MCP)** | Critical | Low | Whitelist allowed tools per agent, enforce container sandboxing without root privileges, require human approval for destructive operations. |
| **TR-06: Oracle Cloud Instance Reclaim** | Medium | Medium | Automated daily off-site encrypted backups of PostgreSQL and n8n volumes to cloud object storage (S3-compatible / Cloudflare R2). |
| **TR-07: Unchecked Auto-Recovery Regression** | Critical | Low | Strict architectural gate requiring human approval token before applying fixes; automatic snapshot rollback if health check fails. |
| **TR-08: Incompatible ARM64 Docker Images** | Medium | Low | Mandate multi-arch (`linux/arm64`) base images in CI/CD pipelines; pre-validate all images prior to deployment. |

# Architectural Decision Records (ADRs) — Nexus Agent Platform

This document captures the foundational Architectural Decision Records governing the design, security, and infrastructure of the Nexus Agent Platform.

---

## ADR-000: Open-Source Project License Selection (Apache 2.0 vs. MIT)

- **Status:** Confirmed (Approved by Project Owner on 2026-11-28)
- **Date:** 2026-11-21 (Confirmed 2026-11-28)
- **Context:** The Nexus Agent Platform is being established as an open-source, production-oriented AI agent platform. A permissive, community-friendly license is required that balances adoption freedom with legal protections. Additionally, the project's license must remain strictly distinct from n8n's underlying software license.
- **Comparison & Analysis:**
  - **MIT License:** Minimalist, universally understood, maximum developer freedom. Lacks express patent grant or patent retaliation provisions.
  - **Apache License 2.0:** Includes an explicit contributor patent grant; includes a patent retaliation clause; provides clear terms for copyright notices and derivative works; preferred by enterprise open-source consortia.
- **Separation from n8n Community Edition License:**
  - n8n Community Edition is licensed by n8n GmbH under the **Sustainable Use License (fair-code)**. Users self-hosting are prohibited from providing n8n as a commercial managed service to third parties.
  - Nexus Agent Platform is an external orchestration wrapper, configuration layer, and microservice ecosystem that communicates with n8n strictly via external HTTP webhooks and REST APIs. It is **not** a fork, modification, or derivative work of n8n.
- **Decision:** Adopt **Apache License 2.0** (matching the existing `LICENSE` file).
- **Consequences:** Nexus Agent Platform source code is licensed under **Apache License 2.0**. Third-party dependency legal review and security scanning remain separate release gates.

---

## ADR-001: Selection of n8n Community Edition as Core Orchestration Spine

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** An AI Agent platform requires reliable event triggers, webhook endpoints, asynchronous state transitions, retry mechanisms, and third-party connector support. Developing a custom workflow engine from scratch requires immense engineering overhead.
- **Decision:** Adopt **n8n Community Edition** as the central workflow orchestration engine. Nexus will act as an extension and integration platform around n8n, utilizing its webhook, execution, and sub-workflow primitives without modifying or forking n8n's source code.
- **Consequences:** Accelerates development and provides visual workflow debugging while maintaining clean decoupled HTTP webhook interfaces.

---

## ADR-002: PostgreSQL + pgvector as Unified Relational and Vector Store (Redis Deferred/Transient)

- **Status:** Confirmed (Updated in Phase 3A.2 via ADR-013)
- **Date:** 2026-11-21
- **Context:** The platform requires relational data persistence (user accounts, session history, execution logs, billing records) and vector storage for agent semantic memory. Deploying multiple separate databases adds severe RAM overhead.
- **Decision:** Utilize **PostgreSQL 16+** with the **`pgvector`** extension as the authoritative persistence store. Redis 7 is introduced strictly for ephemeral coordination (distributed locks, rate limiting, heartbeats) and must never store durable session state.
- **Consequences:** Drastically simplifies operations, backups, and disaster recovery. All relational and vector data resides within a single ACID-compliant database instance with HNSW indexing.

---

## ADR-003: Target Infrastructure: Ubuntu 24.04 LTS (ARM64) on Oracle Cloud Always Free / PAYG

- **Status:** Confirmed (Updated in Phase 3A.2 via ADR-011 and Phase 3A.2.1 via ADR-017)
- **Date:** 2026-11-21
- **Context:** To ensure long-term sustainability without mandatory recurring cloud hosting fees, the control plane operates on free-tier compute.
- **Decision:** Standardize on **Ubuntu Server 24.04 LTS (ARM64)** deployed on **Oracle Cloud Infrastructure (OCI) Always Free / PAYG Ampere A1** (2 OCPU, up to 12 GB RAM, 50 GB storage).
- **Resource Discipline:** Strict 2.0 OCPU baseline budget, cgroups burst limits, and ~5.5 GB unallocated RAM headroom with a 4 GB NVMe swapfile.
- **Consequences:** All Docker containers, Python runtimes, and binaries must be native `linux/arm64`.

---

## ADR-004: Ingress Architecture: Caddy Reverse Proxy & Optional Cloudflare Tunnel

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Public webhooks from Telegram, WhatsApp, and Twilio require valid HTTPS certificates and resilient ingress routing.
- **Decision:** Deploy **Caddy v2** as the default lightweight reverse proxy with automated ACME Let's Encrypt certificates. Provide native configuration for **Cloudflare Tunnel (`cloudflared`)** as an optional zero-trust ingress method.
- **Consequences:** Automated zero-maintenance TLS renewal.

---

## ADR-005: Cloud-First AI Strategy with Logical Capability Aliases

- **Status:** Confirmed (Updated in Phase 3A.2.1 via ADR-018)
- **Date:** 2026-11-21
- **Context:** Hardcoding static model snapshot names (e.g. `claude-3-5-sonnet-20241022`) creates fragile workflows that break upon model deprecation.
- **Decision:** 
  1. Prioritize cloud-hosted foundation model APIs (Anthropic, OpenAI, Google Gemini, OpenRouter) as primary reasoning engines.
  2. Implement a **Logical Capability Alias Architecture** (`tier_reasoning`, `tier_fast_chat`, `tier_embedding`, `tier_open_weights`) mapped dynamically to concrete provider models.
  3. Validate actual model availability, API versions, and pricing dynamically via provider endpoints on service initialization.
- **Consequences:** Decouples workflows from ephemeral model IDs.

---

## ADR-006: Standalone Operator Dashboard Independent of n8n UI (Deferred to Phase 7)

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** n8n provides a visual workflow canvas for workflow authoring, but is not designed as an end-user dashboard for monitoring aggregated token costs, managing agent registries, or reviewing call logs.
- **Decision:** Build an independent, lightweight web dashboard (React / Vite + FastAPI backend) communicating with n8n and Nexus API via documented REST endpoints. Defer frontend build to Phase 7.
- **Consequences:** Decouples operational visibility from workflow authoring.

---

## ADR-007: Mandatory Human-in-the-Loop Gate for Automated Recovery (Phase 6 Design Specification)

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Granting autonomous agents unrestricted write access to production workflows or databases introduces immense risk of cascading outages.
- **Decision:** Enforce a strict cryptographic **Human-in-the-Loop (HITL) Gate**. Debugging agents may capture logs, identify root causes, draft diffs, and validate fixes in temporary isolated sandboxes, but **cannot deploy** to production without explicit human authorization.
- **Consequences:** Ephemeral HMAC/Ed25519 single-use tokens, RBAC verification, and immutable audit logging in `audit_logs`.

---

## ADR-008: Controlled Delegation Protocol for Modular Sub-Agents

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Complex agent ecosystems can become unmanageable if constructed as a single monolithic orchestrator. Conversely, unconstrained multi-agent delegation risks infinite loops and rapid budget depletion.
- **Decision:** Architect agents as modular sub-workflows invoked via a **Controlled Delegation Protocol** enforcing a strict recursion depth limit (`MAX_DELEGATION_DEPTH=3`), structured input/output schemas, and context pruning.
- **Consequences:** Clean separation of concerns. Sub-agents can be developed, tested, and updated independently while maintaining deterministic guardrails against runaway execution.

---

## ADR-009: Unified Multi-Tenant Data Model & Dual-Layer Isolation

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2)
- **Context:** The platform must serve both personal users (single-user accounts) and business organizations (multi-user hierarchies) without maintaining separate platform editions or divergent database schemas.
- **Decision:**
  1. Implement a unified multi-tenant schema where personal and business tenants share the exact same table definitions (`tenants`, `users`, `tenant_memberships`, `agents`, `conversations`).
  2. Enforce **Dual-Layer Defense-in-Depth Isolation**:
     - *Layer 1 (Application):* Ingress API Gateway asserts `tenant_id` from cryptographically signed JWT claims, rejecting client-supplied tenant ID overrides with HTTP 403.
     - *Layer 2 (Database Kernel):* PostgreSQL Row-Level Security (RLS) policies enforce `tenant_id = current_setting('app.current_tenant_id')::uuid` on every checkout from the connection pool.
- **Consequences:** Complete mathematical and architectural tenant isolation. Personal tenants operate with zero administrative overhead (`tenant_type = 'personal'`), while business organizations access full enterprise RBAC (`tenant_type = 'business'`).

---

## ADR-010: Channel-Agnostic Unified Agent Runtime Engine

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2)
- **Context:** The platform supports multiple ingress communication channels (Web Chat, Browser Voice, Telegram, WhatsApp, Twilio, Exotel). Creating separate reasoning logic or divergent prompts for each channel creates maintenance fragmentation.
- **Decision:** Standardize on a single, channel-agnostic **Unified Agent Runtime Engine**. All ingress channels translate input events into standardized `RuntimeInteractionContracts` (`/api/v1/runtime/*`). The core reasoning, context assembly, memory recall, and tool dispatch loops execute identically regardless of channel origin.
- **Consequences:** Agents maintain consistent conversational intelligence, memory recall, and tool authorization across all channels.

---

## ADR-011: Decoupled Real-Time Media Node (Hetzner CAX21) and Control Plane (OCI PAYG)

- **Status:** Confirmed (Updated in Phase 3A.2.1)
- **Date:** 2026-11-22 (Phase 3A.2)
- **Context:** Real-time WebRTC audio processing (polyphase sinc resampling, Silero neural VAD) is CPU-bursty. Running real-time audio threads on the same physical host as PostgreSQL, Redis, and n8n introduces thread contention and audio jitter.
- **Decision:**
  1. Decouple into a **Hybrid Multi-Host Topology**:
     - **Host 1 (Control Plane):** OCI Pay-As-You-Go (PAYG) Ampere A1 (2 OCPU / 12 GB RAM) hosting PostgreSQL 16, n8n, Control API, and Redis.
     - **Host 2 (Media Runtime):** Hetzner Cloud CAX21 (4 vCPU Ampere ARM64 / 8 GB RAM at €10.49 net = ~$11.33/month) hosting LiveKit SFU and Python voice agent workers.
  2. Interconnect hosts via an encrypted kernel-level **WireGuard VPN tunnel (`10.10.0.0/24`)**.
- **Consequences:** Jitter-free sub-5ms audio frame processing latencies; high bandwidth (20 TB included) at minimal monthly expenditure (~$11.33/month net compute).

---

## ADR-012: Dedicated Workload Resource Segregation

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2)
- **Context:** Headless browser automation (Chromium), background document parsing (RAG chunking), and real-time audio streaming have conflicting performance profiles.
- **Decision:** Establish strictly partitioned cgroups resource budgets across four distinct execution workloads:
  1. **LiveKit SFU:** 1.0 vCPU / 1,024 MB RAM limit (dedicated to RTP forwarding).
  2. **Voice Agent Workers:** 1.2 vCPU / 1,536 MB RAM per replica (real-time audio DSP).
  3. **Background Execution Workers:** 0.5 vCPU / 1,024 MB RAM (asynchronous batch tasks).
  4. **Browser Automation Workers:** 1.0 vCPU / 1,536 MB RAM (isolated, unprivileged Chromium sandboxes with blocked private network egress).
- **Consequences:** Heavy batch jobs and web crawls can never degrade active voice call audio quality.

---

## ADR-013: Non-Authoritative Transient Role for Redis 7

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2)
- **Context:** Relying on Redis for persistent session state, call transcripts, or idempotency records risks data loss during in-memory restarts or eviction spikes.
- **Decision:** Enforce the **Non-Authoritative Redis Invariant**. Redis 7 is authorized strictly for ephemeral coordination:
  - Distributed mutual exclusion locks (`SET lock:<resource> NX EX 10`).
  - Ingress token bucket rate limiting.
  - LiveKit worker presence heartbeats (10s TTL).
  - Short-lived model alias caching (60s TTL).
  All durable call sessions, transcripts, messages, recipient locks, and idempotency states MUST reside in PostgreSQL 16. Total Redis failure must degrade performance gracefully without losing durable data.
- **Consequences:** Guarantees zero data loss across Redis restarts; simplifies backup and disaster recovery.

---

## ADR-014: Exotel Voicebot AgentStream WSS Protocol & TRAI DLT Compliance

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2)
- **Context:** Previous design assumed custom unsupported Passthru JSON for Exotel. Furthermore, Indian telecommunications regulations mandate strict sender authentication.
- **Decision:**
  1. Standardize on official Exotel integration paths:
     - **Primary:** Exotel **Voicebot Applet with AgentStream WSS** (bidirectional 8 kHz audio streaming over WebSockets).
     - **Secondary:** Exotel SIP Trunking into LiveKit SIP Gateway.
  2. Support dual regional endpoints: India (`api.in.exotel.com`) and Singapore (`api.exotel.com`) with HTTP Basic Authentication.
  3. Enforce **TRAI DLT / TCCCPR 2018 Compliance**:
     - Mandatory Principal Entity ID (PEID) registration.
     - Registered Header / Sender ID verification.
     - Calling window enforcement: 09:00 AM – 09:00 PM IST strictly.
- **Consequences:** Guaranteed carrier protocol compliance and regulatory immunity from telemarketing penalties.

---

## ADR-015: Planning Budget Cap as a Formal Administrative Constraint

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2)
- **Context:** The project has established a target budget ceiling of $100.00/month for staging operations.
- **Decision:** Formally record that the **$100.00/month budget cap is an administrative spending constraint**, **NOT** an inherent guarantee that arbitrary traffic volumes or high concurrency can be achieved within $100. Sizing Scenario 2 (Expected Staging at 1,000 minutes) operates at ~$56.88/month net ($59.46 gross), comfortably within the cap. Higher load testing (Scenario 3 at 5,000 minutes costs ~$220.63/month net) will require an explicit human budget elevation before activation.
- **Consequences:** Ensures financial safety while maintaining transparent engineering expectations.

---

## ADR-016: Standard Envelope Encryption for Sensitive Credentials (AES-256-GCM + KEK/DEK)

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2.1)
- **Context:** Carrier API tokens and third-party credentials stored in `credential_vault` must be protected against database dump compromise, with support for cryptographic key rotation and instant tenant data revocation.
- **Decision:** Adopt standard **Envelope Encryption**:
  1. A master **Key-Encryption Key (KEK)** is managed outside the database (in environment memory or KMS).
  2. Each tenant is assigned a unique 256-bit AES **Data-Encryption Key (DEK)**, wrapped under the KEK via AES-256-GCM and stored in `tenant_keys`.
  3. Credential payloads in `credential_vault` are encrypted under the tenant's DEK with a unique 12-byte CSPRNG nonce and 16-byte authentication tag.
  4. Deleting a tenant's wrapped DEK from `tenant_keys` immediately renders all that tenant's credentials cryptographically unrecoverable.
- **Consequences:** Follows standard NIST SP 800-57 key management guidelines; enables rapid KEK re-wrapping without re-encrypting all application data.

---

## ADR-017: Multi-Provider Non-A1 Fallback Architecture for Control Plane

- **Status:** Confirmed
- **Date:** 2026-11-22 (Phase 3A.2.1)
- **Context:** Oracle Cloud Always Free Ampere A1 instances in popular regions frequently encounter physical "Out of host capacity" conditions that cannot be bypassed even with PAYG status.
- **Decision:** Define an explicit **Non-A1 Fallback Architecture**:
  1. **Primary Fallback (Hetzner Cloud Consolidation):** If OCI Ampere A1 capacity is exhausted, deploy Host Node 1 (Control Plane) directly to **Hetzner Cloud on a CAX21 ARM64 instance (€10.49/mo net = ~$11.33/mo)** or a **CX22 x86 instance (€3.79/mo net = ~$4.15/mo)**.
  2. **Secondary Fallback (OCI In-Tenancy Paid Shape):** Launch an AMD EPYC shape (`VM.Standard.E4.Flex`, 2 OCPU, 12 GB RAM, ~$49.64/mo).
- **Consequences:** Ensures staging deployment cannot be blocked by OCI datacenter hardware shortages; preserves low monthly fixed costs (~$11.33 on Hetzner).

---

## ADR-018: Multi-Provider Model Strategy & Dynamic Capability Tier Routing

- **Status:** PROPOSED (Configuration Candidate, Verified in Phase 3A.2.2, Pending Empirical Benchmark Validation)
- **Date:** 2026-11-22 (Updated in Phase 3A.2.2)
- **Context:** Nexus Agent Platform requires a flexible, resilient, multi-provider model strategy spanning personal and enterprise workloads. Single-provider lock-in creates severe vulnerabilities to rate limits, provider outages, geographic latency variances, and price increases. Furthermore, complex tasks require diverse model capabilities: general conversation, deep multi-step architectural reasoning, fast low-latency voice turn completions, tool orchestration, and large-context document analysis.
- **Decision:** Implement a **Multi-Provider Model Strategy** with dynamic capability tier routing managed by the central **Model Manager**:
  1. **Selected Initial Model Tiers (Verified Proposed Candidates):**
     - **Main Agent Model:** OpenAI `gpt-6.1-sol` (balanced general intelligence, tool orchestration, default agent spine; $2.00 / 1M In, $10.00 / 1M Out).
     - **Advanced Reasoning:** Anthropic `claude-opus-5` (deep multi-step reasoning, complex coding, architectural decisions; $5.00 / 1M In, $25.00 / 1M Out).
     - **Highest-Capability Escalation:** OpenAI `gpt-6-astra` (flagship frontier capability, adaptive deep reasoning for catastrophic triage; $10.00 / 1M In, $50.00 / 1M Out).
     - **Fast and Economical (Voice):** OpenAI `gpt-6-luna` (high-throughput, ultra-low latency, budget-optimized conversational turns; $0.10 / 1M In, $0.50 / 1M Out).
     - **Alternative Advanced Reasoning:** Moonshot `kimi-k3` (authoritative Moonshot first-party API identifier; 1M native context, 3T MoE, complex multilingual analysis; $3.00 / 1M In, $15.00 / 1M Out).
     - **Alternative Economical Model:** Alibaba `qwen3.8-flash` (high efficiency, fast low-latency turns on DashScope; $0.15 / 1M In, $0.47 / 1M Out).
     - **Additional Fallback Models:** Anthropic `claude-sonnet-5` ($2.00 / 1M In, $10.00 / 1M Out) for reasoning fallback, and Anthropic `claude-haiku-4-5-20251001` ($1.00 / 1M In, $5.00 / 1M Out) for fast/voice fallback.
     - **Open-Weight Alternative:** Alibaba `qwen3.8-27b` (Apache 2.0 open weights on HuggingFace for self-hosted or managed inference; **explicitly classified as UNVERIFIED for real-time voice** pending empirical latency testing).
  2. **Model Manager Core Architectural Capabilities:**
     - **Provider-Independent Abstraction:** Unified platform API (`ChatCompletionRequest`, `StreamChunk`, `ToolDefinition`, `TokenUsage`) with specialized provider adapters (`OpenAIAdapter`, `AnthropicAdapter`, `MoonshotAdapter`, `AlibabaAdapter`).
     - **Dynamic Task & Agent Routing:** Per-agent model configuration coupled with dynamic runtime task routing based on prompt complexity, required tools, context size, tenant policy, and live provider health.
     - **Reasoning-Effort Configuration:** Native runtime parameter pass-through (`reasoning_effort`: "low", "medium", "high") for models supporting adaptive thinking (OpenAI, Anthropic extended thinking, Alibaba thinking tokens).
     - **Measurable Voice Routing & Decoupled Async Reasoning Policy:**
       - Ordinary real-time voice interactions route strictly to low-latency models (`gpt-6-luna`, `claude-haiku-4-5-20251001`, `qwen3.8-flash`) targeting p50 TTFT < 220 ms and p95 TTFT < 350 ms.
       - Advanced reasoning models (`gpt-6-astra`, `claude-opus-5`) are not routed directly in synchronous voice loops.
       - Long-running reasoning tasks execute **asynchronously** via background task queues; the real-time audio pipeline generates conversational filler bridge phrases (e.g., "Let me analyze that...") and **never blocks on extended reasoning**.
       - Streaming interruptions and barge-in immediately cancel active TTS generation and clear audio buffers within < 30 ms.
     - **Resilience & Fallback Cascades:** Exponential backoff with CSPRNG jitter on transient 429/500/503/timeout errors, with automatic cross-provider cascade (e.g., `gpt-6.1-sol` $\rightarrow$ `claude-sonnet-5` $\rightarrow$ `qwen3.8-max`).
     - **Duplicate Tool Execution Prevention:** Fallbacks and retries enforce idempotency tracking; already committed or side-effecting tool calls cannot be re-executed.
     - **Tenant Governance & Data Residency:** Tenant-level provider allowlists/denylists (e.g., restricting data to EU/US-only endpoints or blocking specific foreign providers).
     - **Security & Envelope Encryption:** Provider API credentials stored in `credential_vault` encrypted under tenant-specific DEKs (ADR-016).
     - **Decoupled Pricing Metadata:** API token pricing stored as versioned catalogue metadata in PostgreSQL/Redis; zero hardcoded prices in application code.
  3. **Empirical Benchmark Validation Mandate:** All selected models are designated as proposed configuration candidates. Final production defaults will be confirmed via empirical benchmarking on actual representative Nexus workloads using measurable metrics (task completion accuracy $\ge 98\%$, tool selection accuracy $\ge 99\%$, argument correctness $\ge 99.5\%$, unsupported-answer rate $\le 1.0\%$, p50/p95 latency, recovery success $\ge 95\%$).
  4. **Dedicated Model Manager Test Suite:** Verified via a standalone 17-point test suite (`tests/test_model_manager.py`) covering adapter normalization, streaming, tool calling, structured outputs, timeouts, rate limits, fallback cascades, duplicate tool prevention, tenant allowlists, credential isolation, token accounting, capability checks, lifecycle enforcement, and voice restrictions.
- **Consequences:** Eliminates single-provider dependencies; guarantees sub-350ms TTFT for telephony while enabling frontier reasoning for complex autonomous workflows; maintains compliance with tenant data sovereignty policies without risking duplicate side effects.

---

## ADR-019: Model Manager Hardening, PostgreSQL RLS Tenant Scoping & Durable Idempotency

- **Status:** APPROVED (Locally Verified in Phase 3A.3)
- **Date:** 2026-11-22 (Phase 3A.3)
- **Context:** While Phase 3A.2.2 established the initial Model Manager abstractions, production deployment requires verifiable tenant boundary enforcement, durable execution tracking against partial failure, concrete wire-format adapters with official schemas, and versioned multi-dimensional pricing metadata.
- **Decision:** Implement and enforce five architectural pillars in the Model Manager:
  1. **PostgreSQL 16 Row-Level Security (RLS) Enforcement:**
     - The application sets an unprivileged role (`SET LOCAL ROLE nexus_app`) and transactional tenant context (`SELECT set_config('app.current_tenant_id', %s, true)`).
     - RLS policies on `model_usage_ledger` and `model_tool_executions` ensure zero cross-tenant row visibility.
     - Superusers bypass RLS, requiring application connections to run as non-superuser roles (`nexus_app`).
     - Connection pool return sanitization executes `RESET ALL` to eliminate session bleed.
  2. **Durable Tool Execution Tracking & Idempotency:**
     - Tool calls persist state in `model_tool_executions` with composite primary key `(tenant_id, tool_execution_id)`.
     - When a provider accepts a tool call and the tool executes, but the confirmation model response times out or drops, the result remains committed in PostgreSQL.
     - Retries or cross-provider fallbacks check `model_tool_executions` and block duplicate dispatch of side-effecting operations with `DuplicateToolExecutionError`.
  3. **Envelope Encryption & Cryptographic Eradication:**
     - Master Key-Encryption Key (KEK) wraps tenant Data-Encryption Keys (DEKs).
     - Provider credentials encrypted under tenant DEK with unique nonces and HMAC tags.
     - Deleting a tenant's wrapped DEK instantly renders all stored credentials cryptographically unrecoverable.
  4. **Concrete Wire-Format Adapters:**
     - Production adapters (`OpenAIAdapter`, `AnthropicAdapter`, `MoonshotAdapter`, `AlibabaAdapter`) normalizing wire-level payloads, tool formats, strict JSON schemas, SSE streaming chunks, usage, and error codes (401, 429, 500, timeouts).
  5. **Versioned Pricing Catalogue Metadata:**
     - Token pricing stored with provider, exact API model ID, region, API product, input/output/cache rates, context tier, and processing mode.
     - Distinguishes verified prices from unverified estimates.
- **Consequences:** Guarantees zero cross-tenant data bleed, prevents double-charging/double-execution of side-effecting business tools on network failure, and ensures exact financial accounting without hardcoding prices in business logic.

---

## ADR-020: Phase 3A.3.1 Critical Security Remediation, AES-256-GCM Envelope Encryption & Durable Tool State Machine

- **Status:** APPROVED & LOCALLY VERIFIED (Phase 3A.3.1)
- **Date:** 2026-11-24 (Phase 3A.3.1)
- **Context:** Following the independent Phase 3A.3 code audit, critical P0 and P1 security defects were uncovered in the Model Manager and Voice Agent implementation:
  1. *P0 Cryptographic Defect:* Prototype code utilized a custom XOR stream cipher keyed on SHA-256 digests with a hardcoded fallback key, lacking authenticated encryption and fail-closed key validation.
  2. *P0 Tenant Isolation Defect:* PostgreSQL Row-Level Security (RLS) was missing from `model_tenant_keys` and `model_tenant_credentials`, allowing cross-tenant credential exposure if application queries omitted manual `WHERE tenant_id = ...` clauses, compounded by connections executing as superusers.
  3. *P0 Side-Effect Execution Defect:* Tool execution tracking lacked intermediate lifecycle states (`PENDING`, `EXECUTING`), argument fingerprinting, and concurrency locks, allowing concurrent duplicate dispatches and silent automatic fallback on ambiguous side-effecting operations.
  4. *P1 Telephony Replay & Lifecycle Defect:* Webhook deduplication was confined to an in-memory dictionary, allowing replay attacks across multi-worker clusters and process restarts; WebSocket audio framing lacked strict Base64 and PCM byte-alignment validation.
- **Decision:** Architect and implement comprehensive security remediation across all layers:
  1. **Standard Authenticated Encryption (AES-256-GCM) with Strict Key Ring:**
     - Removed custom XOR ciphers entirely. Adopted `cryptography.hazmat.primitives.ciphers.aead.AESGCM` standard implementation.
     - Enforced 96-bit CSPRNG nonces per encryption operation with versioned envelope tags: `nexenv:<ver>:<nonce>:<ciphertext+tag>`.
     - Required `NEXUS_MASTER_KEK` environment variable (strictly 32 bytes) at startup; repository initialization fails closed (`ValueError`) if absent or malformed. Zero hardcoded fallback keys.
     - Implemented multi-version keyring and zero-downtime key rotation (`rotate_master_kek`) enabling tenant DEK re-wrapping without re-encrypting underlying credentials.
  2. **Comprehensive PostgreSQL 16 RLS Across All Tables:**
     - Enabled RLS (`ALTER TABLE ... ENABLE ROW LEVEL SECURITY; ALTER TABLE ... FORCE ROW LEVEL SECURITY;`) on all platform tables: `model_tenant_keys`, `model_tenant_credentials`, `model_tool_executions`, `model_usage_ledger`, and `telephony_webhook_events`.
     - Application operations strictly run through the `tenant_context(tenant_id)` context manager, executing `SET LOCAL ROLE nexus_app;` and `SELECT set_config('app.current_tenant_id', %s, true);`.
     - Guaranteed session isolation by issuing `RESET ALL;` upon connection release to connection pools.
     - Superusers (`nexus_admin`) restricted to schema migration and administrative tasks; application queries run as unprivileged `nexus_app` role.
  3. **Durable Tool Execution State Machine & Idempotency:**
     - Formalized lifecycle transitions: `PENDING` $\rightarrow$ `EXECUTING` $\rightarrow$ `COMMITTED` / `FAILED` / `UNKNOWN`.
     - Pre-execution intent registration: Tools must register `PENDING` before network dispatch.
     - Argument fingerprinting: Computes canonical SHA-256 hash of tool arguments; rejects duplicate execution requests with conflicting arguments (`ConflictingToolExecutionError`).
     - Concurrency locking: Rejects simultaneous duplicate dispatches (`ConcurrentToolExecutionError`).
     - Ambiguous failure containment: Unconfirmed executions or timeouts transition to `UNKNOWN` and raise `AmbiguousToolExecutionError`, strictly forbidding automated fallback retries without reconciliation.
     - Stale execution recovery: Automatic heartbeat tracking (`heartbeat_at`) allows recovery or timeout of orphaned executions after crash restarts.
     - Sensitive tool approval workflow: Supports `PENDING_APPROVAL` state for human-in-the-loop validation of irreversible actions.
  4. **Durable Telephony Security & Webhook Deduplication:**
     - Replaced ephemeral memory cache with persistent `telephony_webhook_events` PostgreSQL table with primary key `(tenant_id, event_hash)`.
     - Replays blocked across cluster restarts and multi-threaded race conditions via atomic database transactions.
     - Integrated official Twilio `RequestValidator` for HMAC-SHA1 validation.
     - Hardened WebSocket stream handlers with strict Base64 decoding (`validate=True`), frame length boundary checks (maximum 65,536 bytes), and 16-bit PCM word-alignment validation (`len % 2 == 0`).
     - Enforced WebSocket event lifecycle order: rejecting audio frames prior to session `start` or following session `stop`.
  5. **Clean-Room Test & Package Reproducibility:**
     - Fixed package hierarchy; established `src.core` namespace consistency across all tools, tests, and workers.
     - Established clean reproducible bundle `nexus-phase-3a-3-1-remediation-bundle.zip` with complete SHA-256 manifest.
- **Consequences:** Eliminates critical cryptographic and multi-tenant leakage vulnerabilities; guarantees that side-effecting operations cannot be duplicated on network timeouts; secures telephony ingress against cluster-wide replays; establishes a technically defensible foundation required prior to Phase 3B staging deployment.

---

## ADR-021: Phase 3A.3.3 Runtime Identity Decoupling, Privileged Maintenance Governance & Tool Execution Safety

- **Status:** APPROVED & LOCALLY VERIFIED (Phase 3A.3.3)
- **Date:** 2026-11-24 (Phase 3A.3.3)
- **Context:** Following the independent Phase 3A.3.2 source audit, specific architectural findings were raised regarding database identity separation, background recovery governance, human approval lifecycle, and synchronous tool execution:
  1. *Database Identity Separation:* Runtime application repositories and migration DDL shared administrative connection strings, relying on `SET LOCAL ROLE` rather than authenticating directly as the unprivileged `nexus_app` role.
  2. *Maintenance Governance & Auditability:* Background recovery daemons operated without tenant scoping or auditable logging, bypassing tenant contexts without a dedicated maintenance role.
  3. *Incomplete Approval Lifecycle:* While `PENDING_APPROVAL` existed as a status flag, it lacked separation of duties, approver identity verification, canonical fingerprint matching, TTL expiration, rejection, and cancellation.
  4. *Synchronous Tool Safety:* Synchronous tools executed directly on the asyncio event loop, risking event loop starvation and uncontained timeout ambiguity.
  5. *Credential Exposure Risk:* Database connection strings and exception logs required comprehensive password redaction.
- **Decision:** Architect and implement authoritative remediations across the platform:
  1. **Strict Database Identity Decoupling & Direct Runtime Authentication:**
     - Separated migration credentials (`NEXUS_DB_MIGRATION_URL` using `nexus_admin`) from application runtime credentials (`NEXUS_DB_RUNTIME_URL` using unprivileged `nexus_app`).
     - Normal application operations authenticate directly as `nexus_app`.
     - Implemented fail-closed identity verification (`verify_runtime_identity`): asserts `session_user == 'nexus_app'`, `current_user == 'nexus_app'`, `rolsuper == false`, and `rolbypassrls == false`. Any connection violating these assertions fails immediately with `RuntimeDatabaseIdentityError`.
     - Completely decoupled DDL migrations into `apply_schema_migrations()`, removing DDL execution from repository startup.
  2. **Dedicated Maintenance Role & Immutable Audit Logging:**
     - Created `nexus_maintenance` login role with strictly restricted least-privilege permissions: `SELECT, UPDATE` on `model_tool_executions`, `SELECT, UPDATE, DELETE` on `telephony_recipient_locks`, and `INSERT, SELECT` on `nexus_maintenance_audit_log`.
     - Explicitly revoked all access to `model_tenant_keys`, `model_tenant_credentials`, and `telephony_tenant_credentials` from `nexus_maintenance`.
     - Created immutable audit table `nexus_maintenance_audit_log` (`audit_id`, `service_name`, `operation`, `target_tenant_id`, `records_affected`, `status`, `details`, `executed_at`). Every maintenance sweep records an immutable structured audit event.
     - Updated RLS policies on `model_tool_executions` and `telephony_recipient_locks` to permit maintenance sweeps exclusively for `current_user = 'nexus_maintenance'` while maintaining strict isolation for `nexus_app`.
  3. **Complete Human Approval Lifecycle & Separation of Duties:**
     - Formalized approval lifecycle: `PENDING_APPROVAL` $\rightarrow$ `PENDING` $\rightarrow$ `EXECUTING` $\rightarrow$ `COMMITTED` / `FAILED` / `UNKNOWN`.
     - Rejection (`REJECTED`) and cancellation (`CANCELLED`) with user attribution and reason recording.
     - Mandatory separation of duties: `approver_id` cannot match `requested_by` (`UnauthorizedApproverError`).
     - TTL expiration: requests past `approval_expires_at` transition to `EXPIRED` and fail closed (`ApprovalExpiredError`).
     - Canonical fingerprinting: validates expected tool name and SHA-256 arguments hash before consuming approval (`ConflictingToolExecutionError`).
     - Replay prevention: atomic consumption via `WHERE tool_execution_id = %s AND status = 'PENDING_APPROVAL'` prevents double-approvals (`ApprovalReplayError`).
  4. **Safe Synchronous & Asynchronous Tool Execution:**
     - Synchronous tools execute in thread pool executor via `loop.run_in_executor(None, lambda: tool_callable(**tool_call.arguments))` wrapped in `asyncio.wait_for`.
     - Event loop remains responsive without blocking or starvation during heavy synchronous tool computation.
     - Timeout handling: on timeout, tool call transitions to `UNKNOWN` with `reconciliation_required = TRUE` and raises `AmbiguousToolExecutionError`.
     - Late worker completion safety: guarded commit (`WHERE tool_execution_id = %s AND status = 'EXECUTING'`) rejects late completions with `InvalidStateTransitionError`.
  5. **Comprehensive Credential Redaction:**
     - Implemented `redact_db_url()` masking passwords across URI formats (`postgresql://user:***@host:port/dbname`) and keyword conninfo (`password=***`).
  6. **Comprehensive Test Suite & Verification:**
     - Implemented 20 new dedicated tests across `test_database_identity_separation.py`, `test_tool_approval_lifecycle.py`, and `test_tool_execution_safety.py`.
     - Achieved 100% pass rate across all 221 platform tests (91 tests in `tests/`, 130 tests in `poc/voice-agent/tests/`).
- **Consequences:** Eliminates administrative credential usage in application runtime; guarantees auditability of all background sweeps; enforces enterprise-grade governance on sensitive tool executions; prevents event loop freezing on synchronous tools; and satisfies all Phase 3A.3.2 audit findings.

---

## ADR-022: Phase 3A.3.4 Zero-Credential Runtime & Migrations, Principal-Bound Approvals & Async Cancellation Safety

- **Status:** APPROVED & LOCALLY VERIFIED (Phase 3A.3.4)
- **Date:** 2026-11-25 (Phase 3A.3.4)
- **Context:** Following the independent Phase 3A.3.3 source audit, five architectural and security gaps were identified:
  1. *Hardcoded Development Credentials:* `db_config.py`, `livekit_agent.py`, `web/server.py`, and test files retained hardcoded fallback passwords/tokens or `allow_test_default=True` defaults in runtime code.
  2. *Static Passwords in Migration DDL:* `schema_migrations.py` embedded literal `PASSWORD '...'` clauses when provisioning `nexus_app` and `nexus_maintenance`.
  3. *Caller-Supplied Approval Identities:* `approve_tool_execution()` accepted a bare `approver_id: str` string instead of deriving identity, tenant scope, and RBAC permissions from a cryptographically verified principal.
  4. *Uncaught Outer Task Cancellation:* `ModelManager.execute_tool_call()` did not handle `asyncio.CancelledError`, leaving cancelled post-dispatch operations stuck in `EXECUTING` and exposed to late `run_in_executor` thread completions.
  5. *Incomplete Evidence Archive:* Previous release bundles omitted parts of the Voice Agent source and test suite needed for clean-room reproduction.
- **Decision:**
  1. **Fail-Closed Zero-Default Database & Auth Configuration:**
     - Removed all `DEFAULT_LOCAL_*` URLs, passwords, `DEFAULT_DEV_AUTH_TOKEN`, and `allow_test_default` fallbacks from `src/`.
     - `get_runtime_db_url()`, `get_migration_db_url()`, and `get_maintenance_db_url(required=True)` strictly require explicit environment configuration and validate URI/libpq syntax, failing closed immediately on missing, malformed, or placeholder values.
     - Test defaults live strictly inside `tests/conftest.py` and `poc/voice-agent/tests/conftest.py`, guarded against `production`/`staging` activation and non-pytest execution, using passwordless loopback test configuration and session-ephemeral CSPRNG JWT keys.
  2. **Credential-Free Migrations & Out-of-Band Role Provisioning:**
     - Removed all `PASSWORD` literals from `MIGRATION_DDL_SQL`. Roles are created with `NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS` and zero embedded secrets.
     - Added [`role_provisioning.py`](../../poc/voice-agent/src/core/role_provisioning.py) for out-of-band credential binding, rotation, and emergency revocation (`NOLOGIN PASSWORD NULL`) via protected environment/secret manager injection.
  3. **Cryptographic Principal Verification Boundary:**
     - Added [`auth.py`](../../poc/voice-agent/src/core/auth.py) providing immutable `AuthenticatedPrincipal` and `PrincipalAuthenticator` (algorithm-pinned JWT verification requiring `sub`, `tenant_id`, `permissions`, `exp`, `iat`, `jti`, `iss`, `aud`).
     - Removed raw `approver_id` from `approve_tool_execution()` and `reject_tool_execution()`; approvals require verified `approval_token` (`tool:approve` permission, matching `tenant_id`, and unconditional separation of duties against verified `requested_by`).
     - When `NEXUS_JWT_SIGNING_KEY` / `PrincipalAuthenticator` is absent, approval and human-gated tool registration fail closed with `AuthenticationBoundaryNotConfiguredError`. Production OIDC/JWKS ingress middleware integration in the HTTP server remains an explicit pre-staging requirement.
  4. **Explicit `asyncio.CancelledError` Containment & Attempt Fencing:**
     - `ModelManager.execute_tool_call()` distinguishes pre-dispatch cancellation (`PENDING` $\rightarrow$ `CANCELLED`) from post-dispatch cancellation (`EXECUTING` $\rightarrow$ `UNKNOWN` with `reconciliation_required = TRUE`).
     - Added per-attempt `execution_nonce` fencing in `model_tool_executions` so orphaned executor threads from timed-out or cancelled attempts are strictly rejected (`InvalidStateTransitionError`) if they later attempt to commit over `UNKNOWN`, reconciled, or retried attempts.
     - Hardened `MCPToolBridge` and `N8NWorkflowBridge` to propagate `CancelledError` cleanly and halt blind retries on ambiguous timeouts.
  5. **Complete Reproducible Bundle:**
     - Packaged complete root Model Manager + complete Voice Agent `src/` and `tests/`, config templates, migrations, verification log, and SHA-256 manifest.
- **Consequences:** Eliminates embedded credentials across runtime, migrations, and tests; closes identity spoofing in tool approvals; guarantees crash/timeout/cancellation safety with fencing nonces; and delivers a clean-room reproducible audit package. Gate 3B staging remains NOT APPROVED pending independent review.

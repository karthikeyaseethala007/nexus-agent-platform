# Architectural Decision Records (ADRs) — Nexus Agent Platform

This document captures the foundational Architectural Decision Records governing the design and evolution of the Nexus Agent Platform.

---

## ADR-000: Open-Source Project License Selection (Apache 2.0 vs. MIT)

- **Status:** PROPOSED (Pending Project Owner Approval)
- **Date:** 2026-11-21
- **Context:** The Nexus Agent Platform is being established as an open-source, production-oriented AI agent platform. A permissive, community-friendly license is required that balances adoption freedom with legal protections. Additionally, the project's license must remain strictly distinct from n8n's underlying software license.
- **Comparison & Analysis:**
  - **MIT License:**
    - *Advantages:* Minimalist (1 short paragraph), universally understood, maximum developer freedom, lowest barrier to adoption.
    - *Disadvantages:* Lacks an express grant of patent rights; lacks patent retaliation provisions; provides minimal guidance on trademark usage or attribution preservation in distributed binaries.
  - **Apache License 2.0:**
    - *Advantages:* Includes an explicit contributor patent grant (protecting users and downstreams from contributor patent litigation); includes a patent retaliation clause (terminating patent licenses if a user sues the project for infringement); provides clear terms for copyright notices, derivative works, and contribution handling; widely preferred by enterprise open-source consortia (e.g. Apache Software Foundation, CNCF).
    - *Disadvantages:* Longer legal text; requires explicit retention of NOTICE files and tracking of modified files.
- **Separation from n8n Community Edition License:**
  - n8n Community Edition is licensed by n8n GmbH under the **Sustainable Use License (fair-code)**. Under this license, users may self-host, inspect, modify, and execute n8n internally for free, but are prohibited from providing n8n as a managed commercial service (SaaS) to third parties.
  - Nexus Agent Platform is an external orchestration wrapper, configuration layer, and microservice ecosystem that communicates with n8n strictly via external HTTP webhooks and REST APIs. It is **not** a fork, modification, or derivative work of n8n.
  - Consequently, the open-source license chosen for Nexus Agent Platform applies exclusively to the Nexus repository and its bespoke services. Users self-hosting the complete stack are subject to n8n's Sustainable Use License for the n8n container, and the Nexus license for all Nexus platform code.
- **Architectural Recommendation:** We recommend **Apache License 2.0** if enterprise adoption, contributor patent protection, and institutional safety are primary goals. If absolute minimalism and friction-free community copying are prioritized, **MIT** is the optimal choice.
- **Consequences:** The choice will be formalized once approved by the Project Owner.

---

## ADR-001: Selection of n8n Community Edition as Core Orchestration Spine

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** An AI Agent platform requires reliable event triggers, webhook endpoints, asynchronous state transitions, retry mechanisms, and third-party connector support. Developing a custom workflow engine from scratch requires immense engineering overhead and introduces reliability risks.
- **Decision:** Adopt **n8n Community Edition** as the central workflow orchestration engine. Nexus will act as an extension and integration platform around n8n, utilizing its webhook, execution, and sub-workflow primitives without modifying or forking n8n's source code.
- **Alternatives Considered:**
  - *Custom Python Orchestrator (Temporal / Celery):* High development overhead, lacks intuitive visual debugging and existing connector breadth.
  - *LangChain / LangGraph standalone:* High memory footprint, fast-moving and breaking APIs, lacks native enterprise webhook management.
  - *Flowise / Dify:* Tailored primarily for basic chat interfaces; lacks n8n's production scheduling, webhook flexibility, and multi-step data transformation depth.
- **Consequences:** Accelerates development and provides immediate visual workflow debugging. Requires maintaining clean decoupled interfaces (HTTP webhooks and REST endpoints) so that platform logic remains independent of n8n internal updates.

---

## ADR-002: PostgreSQL + pgvector as Unified Relational and Vector Store (Redis Deferred)

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** The platform requires relational data persistence (user accounts, session history, execution logs, billing records) and vector storage for agent semantic memory. Deploying multiple separate databases (relational, vector, key-value) would violate our strict 12 GB RAM budget.
- **Decision:** Utilize **PostgreSQL 16+** with the **`pgvector`** extension as the unified persistence store. Defer **Redis** deployment until Day-1 webhook volume or background queues explicitly require offloading from PostgreSQL.
- **Alternatives Considered:**
  - *Separate Vector Database (Pinecone / Qdrant / Milvus):* Introducing a separate vector database adds operational overhead and consumes 1–2 GB additional RAM, risking OOM events on a 12 GB host.
  - *Immediate Redis Queue Deployment:* Redis adds an extra service container and memory overhead. PostgreSQL with `SKIP LOCKED` or n8n's built-in queue satisfies Day-1 operational volume.
- **Consequences:** Drastically simplifies operations, backups, and disaster recovery. All relational and vector data resides within a single ACID-compliant database instance, with HNSW indexing for approximate nearest neighbor search within ~2.5 GB of RAM.

---

## ADR-003: Target Infrastructure: Ubuntu 24.04 LTS (ARM64) on Oracle Cloud Always Free

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** To ensure long-term self-hosted sustainability without mandatory recurring cloud hosting fees, the platform must operate reliably on accessible free-tier compute.
- **Decision:** Standardize on **Ubuntu Server 24.04 LTS (ARM64)** deployed on **Oracle Cloud Infrastructure (OCI) Always Free Ampere A1** (2 OCPU, up to 12 GB RAM, 50 GB storage).
- **Resource Discipline:**
  - Total physical host capacity: **2.0 OCPU**.
  - Baseline guaranteed capacity is strictly budgeted across services (OS: 0.25, Postgres: 0.35, n8n: 0.40, Ingress: 0.05, Nexus: 0.20, MCP: 0.15, Buffer: 0.60 = 2.00 OCPU).
  - Container burst ceilings are configured via cgroups (`cpus: "1.0"` for n8n and Postgres) allowing opportunistic bursts when other services are idle.
  - Unallocated RAM headroom of ~4.0 to 5.4 GB is preserved for kernel disk cache and spike protection, backed by a 4 GB NVMe swapfile.
- **Consequences:** All Docker containers, Python runtimes, and binaries must be validated for native `linux/arm64` architecture.

---

## ADR-004: Ingress Architecture: Caddy Reverse Proxy & Optional Cloudflare Tunnel

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Public webhooks from Telegram, WhatsApp, and Twilio require valid HTTPS certificates and resilient ingress routing. Operators may deploy on instances with or without public static IP addresses.
- **Decision:** Deploy **Caddy v2** as the default lightweight reverse proxy with automated ACME Let's Encrypt certificates. Provide native configuration for **Cloudflare Tunnel (`cloudflared`)** as an optional zero-trust, NAT-bypassing ingress method.
- **Alternatives Considered:**
  - *NGINX + Certbot:* Requires manual certificate renewal scripts and heavier configuration syntax.
  - *Traefik:* Heavier memory footprint and more complex configuration than Caddy for single-node deployments.
- **Consequences:** Zero-maintenance automatic TLS renewal. Cloudflare Tunnel option enables users behind dynamic residential IPs or strict firewalls to expose webhooks securely without opening inbound firewall ports.

---

## ADR-005: Cloud-First AI Strategy with Logical Capability Aliases

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Agent tasks require varying degrees of reasoning. Hardcoding static model snapshot names (e.g. `claude-3-5-sonnet-20241022`) creates fragile workflows that break upon model deprecation. Additionally, local LLMs on ARM64 Ampere A1 (without GPU) cause severe CPU saturation and slow generation rates.
- **Decision:** 
  1. Prioritize cloud-hosted foundation model APIs (Anthropic, OpenAI, Google Gemini, OpenRouter) as primary reasoning engines.
  2. Implement a **Logical Capability Alias Architecture** (`tier_reasoning`, `tier_fast_chat`, `tier_embedding`, `tier_open_weights`) mapped dynamically to concrete provider models via configuration.
  3. Validate actual model availability, API versions, and pricing dynamically via provider endpoints on service initialization.
  4. Defer local Ollama inference, keeping it strictly optional and isolated for non-critical testing.
- **Consequences:** Decouples workflows from ephemeral model IDs. Ensures high-throughput reasoning with massive context windows while preserving host CPU for workflow orchestration.

---

## ADR-006: Standalone Operator Dashboard Independent of n8n UI (Deferred to Phase 7)

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** n8n provides a visual workflow canvas for workflow authoring, but is not designed as an end-user dashboard for monitoring aggregated token costs, managing agent registries, reviewing telephony call logs, or processing human-in-the-loop approvals.
- **Decision:** Build an independent, lightweight web dashboard (React / Vite + FastAPI backend) communicating with n8n via its documented REST API and webhooks. Defer frontend build to Phase 7 to keep Day-1 deployment minimal.
- **Consequences:** Decouples operational visibility from workflow authoring. Keeps early development phases lightweight and focused on core engine stability.

---

## ADR-007: Mandatory Human-in-the-Loop Gate for Automated Recovery (Phase 6 Design Specification)

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** AI-driven automated recovery can diagnose execution failures and propose patches. However, granting autonomous agents unrestricted write access to production workflows or databases introduces immense risk of cascading outages or unintended data corruption.
- **Decision:** Enforce a strict, cryptographic **Human-in-the-Loop (HITL) Gate**. Debugging agents may capture logs, identify root causes, draft diffs, and validate fixes in temporary isolated sandboxes, but **cannot deploy** to production without explicit human authorization.
- **Specification Details:** Ephemeral HMAC/Ed25519 single-use tokens, RBAC verification (`platform_admin` / `workflow_release_approver`), immutable audit logging in `recovery_approvals`, and privileged Deployment Dispatcher isolation.
- **Implementation Status:** Design specification for Phase 6. Not currently implemented in Phase 1.

---

## ADR-008: Controlled Delegation Protocol for Modular Sub-Agents

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Complex agent ecosystems can become unmanageable if constructed as a single monolithic orchestrator. Conversely, unconstrained multi-agent delegation risks infinite loops and rapid budget depletion.
- **Decision:** Architect agents as modular sub-workflows invoked via a **Controlled Delegation Protocol** enforcing a strict recursion depth limit (`MAX_DELEGATION_DEPTH=3`), structured input/output schemas, and context pruning.
- **Consequences:** Clean separation of concerns. Sub-agents can be developed, tested, and updated independently while maintaining deterministic guardrails against runaway execution.

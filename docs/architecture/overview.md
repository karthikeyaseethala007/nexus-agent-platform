# Architecture Overview — Nexus Agent Platform

## 1. Executive Summary

**Nexus Agent Platform** is an enterprise-grade, multi-tenant AI Agent Platform engineered around **n8n Community Edition** as its workflow orchestration spine and **LiveKit** as its real-time conversational media transport. The platform empowers both **personal users** and **business organizations** to run, monitor, and scale autonomous AI agents across diverse communication channels (Web Chat, Browser Voice, Telegram, WhatsApp Business, and PSTN Telephony via Twilio and Exotel) and leading foundation models (Anthropic Claude, OpenAI, Google Gemini, OpenRouter).

Nexus operates as an **extension and integration platform** around n8n without forking or modifying n8n core code. The target platform is architected across **five bounded logical tiers**:
1. **Layer A: Control Plane:** Identity, authentication, multi-tenant RBAC, Agent Registry, Model Manager, Credential Vault, and usage accounting.
2. **Layer B: Communication Layer:** Ingress gateways normalizing Web Chat, Browser Voice, Telegram, WhatsApp, Twilio, and Exotel into a single runtime contract.
3. **Layer C: Execution & Media Layer:** Real-time WebRTC media routing via LiveKit SFU, Python voice agent workers, background batch workers, and sandboxed browser automation workers.
4. **Layer D: Platform Services:** Shared Model Manager, Memory Service (pgvector), Knowledge Service, MCP Tool Hub, n8n integration bridge, and Human-in-the-Loop (HITL) approval gates.
5. **Layer E: Data & Persistence Layer:** PostgreSQL 16 with `pgvector` as the durable relational and vector foundation; Redis 7 strictly as an ephemeral cache and lock coordinator.

For comprehensive architectural specifications, refer to:
- [Consolidated Target Architecture](consolidated-target-architecture.md)
- [Multi-Tenant Data Model & Schema](multi-tenant-data-model.md)
- [Tenant Isolation & RBAC Specification](tenant-isolation-rbac.md)
- [Unified Agent Runtime API Design](unified-runtime-api.md)
- [Infrastructure Topology & Hardware Placement](infrastructure-topology.md)
- [Network & Firewall Matrix](network-firewall-matrix.md)
- [Resource Sizing & Capacity Model](resource-capacity-model.md)
- [PostgreSQL Connection Budget & Pool Architecture](database-connection-budget.md)
- [Provider Integration Matrix](provider-integration-matrix.md)
- [Comprehensive Cost & Capacity Model](cost-model.md)
- [Voice Agent PoC Integration Map](voice-poc-integration-map.md)
- [STRIDE Threat Model & Security Boundaries](threat-model.md)
- [Reliability, Failover & Disaster Recovery Design](reliability-disaster-recovery.md)
- [Architectural Decision Records (ADRs)](technology-decisions.md)
- [Phase 3A.2 Validation Report](phase-3a-2-validation-report.md)
- [Phase 3A.2.1 Remediation Report](phase-3a-2-1-remediation-report.md)

---

## 2. Core Architectural Tenets

- **Orchestration First:** Leverage n8n's robust execution engine, webhook system, and visual workflow designer for deterministic logic while offloading complex agentic reasoning to modular sub-workflows and dedicated services.
- **Resource Discipline:** Rigorously optimized for constrained environments, specifically an **Ubuntu Server 24.04 LTS (ARM64)** instance on **Oracle Cloud Always Free Ampere A1 (2 OCPU, up to 12 GB RAM)**.
- **Minimal Day-1 Footprint:** Active Day-1 services (Caddy, n8n, PostgreSQL + pgvector, Nexus core adapter) consume ~3.7 GB RAM active and ~0.8 OCPU baseline, leaving **~4.0 to 5.4 GB unallocated RAM headroom** and **1.2 OCPU burst capacity** for kernel caching and spike absorption.
- **Cloud-First AI Strategy:** Rely on cloud-hosted foundation models for high-reasoning tasks; keep local model execution (Ollama) strictly optional and resource-throttled.
- **Controlled Delegation:** Prevent monolithic workflows by decomposing agent interactions into discrete, specialized agents with depth-limited, auditable delegation protocols.
- **Immutable Human Authorization Gate (Phase 6 Design):** Autonomous recovery agents are permitted to inspect errors and test proposed fixes in isolated sandboxes, but are cryptographically and architecturally prevented from applying production workflow, database, or infrastructure modifications without human approval.

---

## 3. High-Level Architecture Diagram

```mermaid
graph TD
    subgraph Users ["User & External Touchpoints"]
        U_TG["Telegram Users"]
        U_WA["WhatsApp Users (Phase 4)"]
        U_VOX["Telephony Calls (Phase 4)"]
        U_OP["Platform Operators"]
    end

    subgraph Perimeter ["Ingress & Security Perimeter (Day-1 Core)"]
        CF["Cloudflare Tunnel / Edge WAF (Optional)"]
        CAD["Caddy Reverse Proxy (TLS Termination)"]
        AUTH["HMAC & Webhook Verifier"]
    end

    subgraph Orchestration ["Central Orchestration Spine (Day-1 Core)"]
        N8N["n8n Community Edition Engine"]
        WF_ROUTER["Domain & Channel Workflow Routers"]
    end

    subgraph NexusServices ["Nexus Platform Services (Phased)"]
        MM["AI Model Manager\n(Routing, Fallback, Cost) - Day-1 Core"]
        REG["Agent Registry & Templates\n(Declarative Specs) - Phase 3/5"]
        MEM["Memory Service\n(PostgreSQL + pgvector) - Day-1 Core"]
        MCP_GW["MCP Integration Layer\n(Sandboxed Runner) - Phase 5"]
        REC_ENG["Reliability & Recovery Engine\n(Error Monitor & Test Sandbox) - Phase 6"]
        DASH["Nexus Operator Dashboard - Phase 7"]
    end

    subgraph ExternalProviders ["AI Providers & MCP Servers"]
        LLM_OAI["OpenAI API"]
        LLM_ANT["Anthropic Claude API"]
        LLM_GEM["Google Gemini API"]
        LLM_OR["OpenRouter API"]
        LLM_OLL["Ollama (ARM64 Local - Deferred/Optional)"]
        MCP_EXT["External MCP Servers"]
    end

    Users --> CF --> CAD --> AUTH --> N8N
    N8N <--> WF_ROUTER
    WF_ROUTER <--> MM
    WF_ROUTER <--> REG
    WF_ROUTER <--> MEM
    WF_ROUTER <--> MCP_GW
    N8N -.->|Execution Failure Webhook| REC_ENG
    REC_ENG -.->|Approval Request| U_OP
    U_OP <--> DASH
    DASH <--> N8N

    MM --> LLM_OAI
    MM --> LLM_ANT
    MM --> LLM_GEM
    MM --> LLM_OR
    MM --> LLM_OLL
    MCP_GW --> MCP_EXT
```

---

## 4. Subsystem Overview & Deployment Phasing

| Subsystem | Primary Role | Implementation Mechanism | Deployment Status |
| :--- | :--- | :--- | :--- |
| **Ingress & Security** | Ingress TLS termination, DDoS mitigation, webhook signature verification | Caddy reverse proxy, optional Cloudflare Tunnel, HMAC middleware | **Day-1 Core (Phase 2)** |
| **Orchestrator** | Event reception, node execution, state management, timer scheduling | n8n Community Edition in Docker | **Day-1 Core (Phase 2)** |
| **Primary Database** | Relational state, execution history, vector embeddings | PostgreSQL 16-alpine with `pgvector` HNSW indexes | **Day-1 Core (Phase 2)** |
| **AI Model Manager** | Multi-provider client abstraction, capability routing, fallback cascade | FastAPI/Python service or modular n8n workflow sub-nodes | **Day-1 Core (Phase 3)** |
| **Agent Registry** | Role definitions, system prompts, tool whitelists, delegation rules | Declarative YAML specifications stored in Git and cached in DB | **Phase 3 & Phase 5** |
| **MCP Integration Layer** | Standardized tool invocation, schema discovery, permission gating | MCP client runtime with containerized tool sandboxing | **Phase 5** |
| **Communication Gateway** | Ingress channels: Telegram, WhatsApp, Telephony | Modular webhook handlers and telephony connectors | **Telegram (Phase 3), Voice/WA (Phase 4)** |
| **Reliability & Recovery** | Automated failure triaging, root cause analysis, isolated candidate testing | Event listener, diagnostic sub-agent, human approval webhook | **Phase 6 Design** |
| **Operator Dashboard** | Operational observability, cost metrics, agent catalog viewer, approval portal | Lightweight React/TypeScript SPA decoupled from n8n core | **Deferred to Phase 7** |
| **Queue / Cache (Redis)** | Background queue offloading | Redis Alpine container | **Deferred until justified** |

---

## 5. Architectural Decision Status

To maintain transparent project governance, decisions are cataloged by status:

### Confirmed Decisions
- **Host OS:** Ubuntu Server 24.04 LTS (ARM64).
- **Physical Compute Envelope:** Oracle Cloud Always Free Ampere A1 (2 OCPU physical allocation, up to 12 GB RAM, 50 GB NVMe storage).
- **Resource Discipline:** Strict 2.0 OCPU baseline budget, cgroups burst limits, and ~4.0 to 5.4 GB unallocated RAM headroom with 4 GB NVMe swapfile.
- **Core Orchestrator:** n8n Community Edition as central workflow engine.
- **Primary Database:** PostgreSQL 16+ with `pgvector` for unified relational and vector storage (Redis deferred).
- **Cloud-First AI Strategy:** Primary reasoning on OpenAI, Anthropic, Gemini, OpenRouter via Logical Capability Aliases (`tier_reasoning`, `tier_fast_chat`, etc.); Ollama deferred.
- **Controlled Delegation:** Strict depth bounding (`MAX_DELEGATION_DEPTH=3`) and context pruning.
- **Human-in-the-Loop Safety:** Mandatory cryptographic approval gate for all self-healing actions modifying production state (Phase 6 design).

### Proposed Decisions (Pending Project Owner Approval)
- **Project Open-Source License:** Apache License 2.0 recommended vs. MIT License (see ADR-000 for comparative analysis and separation from n8n's Sustainable Use License).
- **Ingress Strategy:** Caddy for direct public IP setups; Cloudflare Tunnel for firewalled/NAT setups.
- **Support Service Language:** Python (FastAPI) for AI Model Manager and MCP gateway due to mature LLM/MCP SDK support.
- **Primary Telephony Provider:** Twilio as initial reference provider; Exotel as regional alternative.

### Unresolved Questions & External Dependencies
1. Regional availability and capacity constraints for Oracle Cloud Ampere A1 in the target deployment tenancy.
2. Selection of primary telephony provider (Twilio vs Exotel) depending on geographical jurisdiction and compliance requirements.
3. Actual pricing tiers and model availability validation when Phase 3 begins.

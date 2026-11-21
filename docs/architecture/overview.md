# Architecture Overview — Nexus Agent Platform

## 1. Executive Summary

**Nexus Agent Platform** is an enterprise-grade, self-hosted AI Agent Platform engineered around **n8n Community Edition** as its workflow orchestration spine. The platform enables organizations to design, run, monitor, and continuously improve autonomous and semi-autonomous AI agents across diverse communication channels (Telegram, WhatsApp, voice/telephony) and AI providers (OpenAI, Anthropic Claude, Google Gemini, OpenRouter, and optional local Ollama models).

Nexus is intentionally designed as an **extension and integration platform** built around n8n. It does **not** fork, replace, or rewrite n8n. Instead, it complements n8n by providing:
1. A **Centralized AI Model Manager** for dynamic model routing, fallback cascades, cost tracking, and provider abstraction.
2. A **Persistent Memory Architecture** combining relational session tracking with semantic vector search via PostgreSQL and `pgvector`.
3. A **Model Context Protocol (MCP) Integration Layer** providing secure, sandboxed, and auditable tool access.
4. A **Controlled Agent Registry** facilitating modular agent templates and bounded inter-agent delegation.
5. A **Reliability and Self-Healing Engine** with a strict human-in-the-loop gate for automated failure analysis and controlled recovery.
6. A standalone **Operational Dashboard** for monitoring, metrics, and approval handling.

---

## 2. Core Architectural Tenets

- **Orchestration First:** Leverage n8n's robust execution engine, webhook system, and visual workflow designer for deterministic logic while offloading complex agentic reasoning to modular sub-workflows and dedicated services.
- **Resource Discipline:** Rigorously optimized for constrained environments, specifically an **Ubuntu Server 24.04 LTS (ARM64)** instance on **Oracle Cloud Always Free Ampere A1 (2 OCPU, up to 12 GB RAM)**.
- **Cloud-First AI Strategy:** Rely on cloud-hosted foundation models for high-reasoning tasks; keep local model execution (Ollama) strictly optional and resource-throttled.
- **Controlled Delegation:** Prevent monolithic workflows by decomposing agent interactions into discrete, specialized agents with depth-limited, auditable delegation protocols.
- **Immutable Human Authorization Gate:** Autonomous recovery agents are permitted to inspect errors and test proposed fixes in isolated sandboxes, but are cryptographically and architecturally prevented from applying production workflow, database, or infrastructure modifications without human approval.

---

## 3. High-Level Architecture Diagram

```mermaid
graph TD
    subgraph Users ["User & External Touchpoints"]
        U_TG["Telegram Users"]
        U_WA["WhatsApp Users"]
        U_VOX["Telephony Calls (PSTN)"]
        U_OP["Platform Operators"]
    end

    subgraph Perimeter ["Ingress & Security Perimeter"]
        CF["Cloudflare Tunnel / Edge WAF"]
        CAD["Caddy Reverse Proxy (TLS Termination)"]
        AUTH["HMAC & Webhook Verifier"]
    end

    subgraph Orchestration ["Central Orchestration Spine"]
        N8N["n8n Community Edition Engine"]
        WF_ROUTER["Domain & Channel Workflow Routers"]
    end

    subgraph NexusServices ["Nexus Platform Services"]
        MM["AI Model Manager\n(Routing, Fallback, Cost)"]
        REG["Agent Registry & Templates"]
        MEM["Memory Service\n(PostgreSQL + pgvector)"]
        MCP_GW["MCP Integration Layer\n(Sandboxed Tool Runner)"]
        REC_ENG["Reliability & Recovery Engine\n(Error Monitor & Test Sandbox)"]
        DASH["Nexus Operator Dashboard"]
    end

    subgraph ExternalProviders ["AI Providers & MCP Servers"]
        LLM_OAI["OpenAI API"]
        LLM_ANT["Anthropic Claude API"]
        LLM_GEM["Google Gemini API"]
        LLM_OR["OpenRouter API"]
        LLM_OLL["Ollama (ARM64 Local - Optional)"]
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

## 4. Subsystem Overview

| Subsystem | Primary Role | Implementation Mechanism |
| :--- | :--- | :--- |
| **Ingress & Security** | Ingress TLS termination, DDoS mitigation, webhook signature verification | Caddy reverse proxy, optional Cloudflare Tunnel, custom HMAC-SHA256 middleware |
| **Orchestrator** | Event reception, node execution, state management, timer scheduling | n8n Community Edition in Docker |
| **AI Model Manager** | Unified LLM abstraction, model capability registry, routing, token accounting | FastAPI/Python service or modular n8n workflow sub-nodes |
| **Agent Registry** | Role definitions, system prompts, tool whitelists, delegation rules | Declarative YAML specifications stored in Git and cached in PostgreSQL |
| **Memory System** | Short-term conversation history, execution logs, semantic document embeddings | PostgreSQL 16 with `pgvector` HNSW indexes |
| **MCP Integration Layer** | Standardized tool invocation, schema discovery, permission gating | MCP client runtime with containerized tool sandboxing |
| **Reliability & Recovery** | Automated failure triaging, root cause analysis, isolated candidate testing | Event listener, diagnostic sub-agent, human approval webhook |
| **Operator Dashboard** | Token spend, agent statuses, execution logs, human approval actions | Lightweight React/TypeScript or Svelte web UI decoupled from n8n core |

---

## 5. Architectural Decision Status

To maintain transparent project governance, decisions are cataloged by status:

### Confirmed Decisions
- **Host OS:** Ubuntu Server 24.04 LTS (ARM64).
- **Compute Envelope:** Oracle Cloud Always Free Ampere A1 (2 OCPU, 12 GB RAM, 50 GB storage).
- **Core Orchestrator:** n8n Community Edition as central workflow engine.
- **Database:** PostgreSQL 16+ with `pgvector` for unified relational and vector storage.
- **Cloud-First AI:** Primary reasoning on OpenAI, Anthropic, Gemini, OpenRouter; Ollama strictly optional.
- **Human-in-the-Loop Safety:** Mandatory approval gate for all self-healing actions modifying production state.

### Proposed Decisions (Pending Phase 2 Validation)
- **Ingress Strategy:** Caddy for direct public IP setups; Cloudflare Tunnel for firewalled/NAT setups.
- **Service Language:** Python (FastAPI) for AI Model Manager and MCP gateway due to mature LLM/MCP SDK support.
- **Queue Layer:** Redis deferred unless concurrent webhook volume exceeds PostgreSQL connection pool.

### Unresolved Questions
1. Regional availability and capacity constraints for Oracle Cloud Ampere A1 in the target deployment tenancy.
2. Selection of primary telephony provider (Twilio vs Exotel) depending on geographical jurisdiction and compliance requirements.
3. n8n Community Edition licensing boundaries regarding multi-tenant dashboard integrations.

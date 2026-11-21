# Nexus Agent Platform

> An advanced, self-hosted, multi-model AI Agent Platform built around n8n as its central workflow orchestration engine.

[![License](https://img.shields.io/badge/License-Proposed%20(Pending%20Approval)-yellow.svg)](docs/architecture/technology-decisions.md#adr-000-open-source-project-license-selection-apache-20-vs-mit)
[![Architecture](https://img.shields.io/badge/Architecture-ARM64%20(Ampere%20A1)-brightgreen.svg)](#2-core-technologies--infrastructure)
[![Status](https://img.shields.io/badge/Status-Phase%201%20Foundation-orange.svg)](docs/architecture/roadmap.md)

---

## 1. Vision & Architectural Tenets

**Nexus Agent Platform** is an enterprise-grade extension and integration platform for AI agents. Rather than rewriting workflow orchestration or building yet another monolithic framework, Nexus leverages **n8n Community Edition** as its deterministic workflow spine and pairs it with a centralized AI Model Manager, persistent memory layer, Model Context Protocol (MCP) tool integration, and multi-channel communication gateways.

### Core Principles

1. **Orchestration First, Not Rewriting:** n8n serves as the central visual and logical orchestrator. Nexus extends n8n with modular services and custom agent templates—it does not fork, modify, or replace it.
2. **Resource-Constrained Efficiency:** Engineered specifically for an **Ubuntu Server 24.04 LTS (ARM64)** environment running within an **Oracle Cloud Always Free Ampere A1 (2 OCPU, up to 12 GB RAM, 50 GB NVMe)** footprint.
3. **Day-1 Minimal Deployment:** Day-1 active services (Caddy, n8n, PostgreSQL + pgvector, Nexus core adapter) consume ~3.7 GB RAM active and ~0.8 OCPU baseline, preserving **~4.0 to 5.4 GB unallocated RAM headroom** and **1.2 OCPU burst capacity** for kernel caching and spike absorption. Heavy services (Redis, local Ollama, standalone UI) are deferred until strictly justified.
4. **Logical Model Aliases & Resilience:** Workflows bind to logical capability tiers (`tier_reasoning`, `tier_fast_chat`, `tier_embedding`) rather than static model snapshots. Native multi-provider support (OpenAI, Anthropic Claude, Google Gemini, OpenRouter) includes dynamic routing, automated fallback cascades, and real-time cost accounting.
5. **Controlled Delegation:** Complex tasks are broken down into discrete, specialized sub-agents with strict depth limits (`MAX_DELEGATION_DEPTH=3`) and bounded loop controls rather than sprawling single-workflow monoliths.
6. **Strict Human-in-the-Loop Gate (Phase 6 Design):** Automated self-healing and debugging agents can isolate errors and draft patches in an isolated sandbox, but are architecturally barred from modifying production workflows, databases, or infrastructure without explicit, cryptographically verified human approval.

---

## 2. Core Technologies & Infrastructure

| Layer | Technology | Rationale & Deployment Profile |
| :--- | :--- | :--- |
| **Operating System** | Ubuntu Server 24.04 LTS (ARM64) | Stable LTS kernel with optimized native aarch64 binary packages. |
| **Compute Profile** | 2 OCPU Ampere A1, 12 GB RAM | Oracle Cloud Always Free eligible tier; strictly budgeted baseline capacity. |
| **Orchestration Spine** | n8n Community Edition | Node-based workflow engine with deep ecosystem node support. |
| **Primary Database** | PostgreSQL 16+ | ACID-compliant relational storage for sessions, runs, and configs. |
| **Vector Memory** | `pgvector` extension | Native vector similarity search in PostgreSQL, avoiding separate vector DB overhead. |
| **Ingress & TLS** | Caddy / Cloudflare Tunnel | Lightweight reverse proxy with automated ACME TLS and optional zero-trust tunnel. |
| **Tool Protocol** | Model Context Protocol (MCP) | Controlled client/server tool abstraction with whitelisting and sandboxing. |
| **Queue / Cache** | Redis (Deferred) | Deployed only when background job concurrency demands queue isolation. |

---

## 3. High-Level Architecture

```mermaid
graph TD
    subgraph Channels ["Ingress & Channels"]
        TG["Telegram Bot (Day-1)"]
        WA["WhatsApp Cloud API (Phase 4)"]
        VOX["Telephony Calls (Phase 4)"]
        DASH["Operator Dashboard (Phase 7)"]
    end

    subgraph Perimeter ["Security Perimeter (Day-1 Core)"]
        CF["Cloudflare Tunnel / Caddy Proxy"]
        AUTH["Ingress Auth & HMAC Verifier"]
    end

    subgraph Core ["Central Orchestration Engine (Day-1 Core)"]
        N8N["n8n Workflow Engine"]
        ROUTER["Execution Router"]
    end

    subgraph Services ["Nexus Modular Services"]
        MM["AI Model Manager\n(Routing, Fallback, Cost) - Core"]
        REG["Agent Registry\n(YAML Specs) - Phase 3/5"]
        MEM["Memory Service & pgvector - Core"]
        MCP["MCP Tool Gateway - Phase 5"]
        RECOV["Recovery & Debug System - Phase 6"]
    end

    subgraph LLMs ["External AI Providers"]
        OAI["OpenAI"]
        ANT["Anthropic"]
        GEM["Google Gemini"]
        OR["OpenRouter"]
        OLL["Ollama - Deferred/Optional"]
    end

    Channels --> CF --> AUTH --> N8N
    N8N <--> ROUTER
    ROUTER <--> MM
    ROUTER <--> REG
    ROUTER <--> MEM
    ROUTER <--> MCP
    N8N -.->|Execution Failure| RECOV
    MM --> LLMs
```

---

## 4. Repository Structure

```text
nexus-agent-platform/
├── README.md                           # Project vision, architecture overview, quickstart
├── LICENSE                             # License file (Pending project owner approval)
├── CONTRIBUTING.md                      # Engineering standards, conventions & PR process
├── SECURITY.md                         # Security policy, threat boundaries & disclosure
├── CHANGELOG.md                        # Version history & release notes
├── .gitignore                          # Strict file exclusions preventing secret leaks
├── .env.example                        # Template environment variables (placeholders only)
│
├── infrastructure/                     # Deployment & host management
│   ├── oracle-cloud/                   # ARM64 provisioning scripts & OCI configuration
│   ├── docker/                         # Docker Compose setups & service definitions
│   ├── caddy/                          # Caddyfile configurations & reverse proxy settings
│   ├── cloudflare/                     # Cloudflare Tunnel ingress configurations
│   ├── backups/                        # Automated database & volume backup jobs
│   └── monitoring/                     # Health check probes & resource metrics
│
├── services/                           # Nexus platform micro-services & extensions
│   ├── api-gateway/                    # Centralized REST / Webhook ingress coordinator
│   ├── communication-gateway/          # Telegram, WhatsApp, & Telephony connectors
│   ├── ai-model-manager/               # Multi-provider routing, fallback & cost tracking
│   ├── agent-registry/                 # Agent specifications, templates & lifecycle
│   ├── memory-service/                 # Short/long-term memory & pgvector RAG adapter
│   └── dashboard/                      # Independent operations and approvals web UI
│
├── agents/                             # Agent specifications & system prompts
│   ├── architecture/                   # System design, ADR authoring, schema reviews
│   ├── development/                    # Code generation, backend, frontend, refactoring
│   ├── security/                       # Threat modeling, vulnerability scans, audit
│   ├── testing/                        # Unit, integration, and E2E test generators
│   ├── devops/                         # Dockerfile, CI/CD, and infrastructure validators
│   └── operations/                     # Log analytics, incident triaging, reliability
│
├── workflows/                          # Modular n8n workflow export definitions
│   ├── core/                           # Router, sub-workflow delegation, agent runners
│   ├── telegram/                       # Telegram webhook handlers & responders
│   ├── whatsapp/                       # WhatsApp Cloud API messaging workflows
│   ├── voice/                          # Telephony webhooks, STT/TTS voice pipelines
│   ├── debugging/                      # Error capture, diagnostic agent triggers
│   └── monitoring/                     # Periodic health and resource monitors
│
├── integrations/                       # Provider client SDKs & MCP wrappers
│   ├── openai/                         # OpenAI API adapter & structured outputs
│   ├── anthropic/                      # Anthropic Claude client with tool use
│   ├── gemini/                         # Gemini 1.5 Pro / Flash adapter
│   ├── openrouter/                     # OpenRouter unified multi-model client
│   ├── ollama/                         # Local ARM64 Ollama connection adapter
│   └── mcp/                            # Model Context Protocol client & tool registry
│
├── database/                           # Persistence schemas and evolution
│   ├── migrations/                     # Versioned SQL migration files
│   └── schemas/                        # Relational & vector DDL definitions
│
├── tests/                              # Automated test suites
│   ├── unit/                           # Isolated unit tests for platform services
│   ├── integration/                    # End-to-end workflow & database tests
│   └── security/                       # Boundary validation & prompt-injection tests
│
├── docs/                               # Comprehensive project documentation
│   ├── architecture/                   # Architectural Decision Records (ADRs) & specs
│   ├── setup/                          # Local development & developer prerequisites
│   ├── deployment/                     # Ubuntu 24.04 ARM64 & OCI deployment guides
│   ├── integrations/                   # Channel & provider setup guides
│   └── security/                       # Threat models & permission matrix
│
└── .github/
    └── workflows/                      # CI/CD pipelines (linting, tests, ARM64 builds)
```

---

## 5. Architectural Documents

Detailed architecture specifications are maintained in the [`docs/architecture/`](docs/architecture/) directory:

- [Architecture Overview](docs/architecture/overview.md) — System philosophy, core components, and high-level structure.
- [System Design & Specifications](docs/architecture/system-design.md) — 10-section engineering blueprint: resource budgets, data flows, AI Model Manager, Agent Registry, MCP sandboxing, memory schema, and benchmark requirements.
- [Architectural Decision Records (ADRs)](docs/architecture/technology-decisions.md) — ADR-000 through ADR-008 documenting technology choices and trade-offs.
- [Implementation Roadmap](docs/architecture/roadmap.md) — Phased milestones from initialization to production release.
- [Threat Model & Security Boundaries](docs/architecture/threat-model.md) — STRIDE security assessment and boundary controls.
- [External Reference Audit Plan](docs/architecture/external-audit-plan.md) — Protocol for auditing and adapting external Claude Code agent libraries.

---

## 6. Safety & Human Approval Rules

1. **Zero Secret Leaks:** No API keys, credentials, or `.env` files containing real secrets may ever be committed.
2. **Non-Destructive Operations:** Automated agents and scripts must never execute destructive commands or drop database tables without reviewed migrations.
3. **Human Gatekeeper for Self-Healing (Phase 6 Design):** The automated recovery system may identify faults, capture logs, and propose fixes in an isolated sandbox, but **must never** apply modifications to production workflows, databases, or infrastructure without explicit, cryptographically verified human approval.
4. **Delegation Depth Limits:** Sub-agent recursion is strictly capped (`MAX_DELEGATION_DEPTH=3`) to prevent runaway token spend and infinite execution loops.

---

## 7. License Governance

The open-source license for the Nexus Agent Platform is currently **Proposed (Pending Approval)** between **Apache License 2.0** (recommended) and **MIT License**. See [ADR-000](docs/architecture/technology-decisions.md#adr-000-open-source-project-license-selection-apache-20-vs-mit) for detailed trade-offs and the explicit separation from n8n's Sustainable Use License.

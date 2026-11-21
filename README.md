# Nexus Agent Platform

> An advanced, self-hosted, multi-model AI Agent Platform built around n8n as its central workflow orchestration engine.

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Architecture](https://img.shields.io/badge/Architecture-ARM64%20%7C%20x86__64-brightgreen.svg)](#core-technologies)
[![Status](https://img.shields.io/badge/Status-Phase%201%20Foundation-orange.svg)](docs/architecture/roadmap.md)

---

## 1. Vision & Architectural Tenets

**Nexus Agent Platform** is an enterprise-grade extension and integration platform for AI agents. Rather than rewriting workflow orchestration or building yet another monolithic framework, Nexus leverages **n8n Community Edition** as its deterministic workflow spine and pairs it with a centralized AI Model Manager, persistent memory layer, Model Context Protocol (MCP) tool integration, and multi-channel communication gateways.

### Core Principles

1. **Orchestration First, Not Rewriting:** n8n serves as the central visual and logical orchestrator. Nexus extends n8n with modular services and custom agent templates—it does not fork or replace it.
2. **Resource-Constrained Efficiency:** Engineered specifically to run within conservative footprints (e.g., Oracle Cloud Always Free Ampere A1 ARM64: 2 OCPU, up to 12 GB RAM) without unbounded memory growth or runaway billing.
3. **Multi-Model Resilience:** Native multi-provider support (OpenAI, Anthropic Claude, Google Gemini, OpenRouter, and optional local Ollama) with intelligent routing, automatic fallback cascades, token tracking, and cost accounting.
4. **Controlled Delegation:** Complex tasks are broken down into discrete, specialized sub-agents with strict depth limits and bounded loop controls rather than sprawling single-workflow monoliths.
5. **Strict Human-in-the-Loop:** Automated self-healing and debugging agents can isolate errors, inspect logs, and draft patches, but are strictly barred from modifying production workflows, databases, or infrastructure without explicit human approval.

---

## 2. Core Technologies & Infrastructure

| Layer | Technology | Rationale & Deployment Profile |
| :--- | :--- | :--- |
| **Operating System** | Ubuntu Server 24.04 LTS (ARM64) | Stable LTS kernel with optimized native aarch64 binary packages. |
| **Compute Profile** | 2 OCPU Ampere A1, 12 GB RAM | Oracle Cloud Always Free eligible tier; strictly budgeted. |
| **Orchestration Spine** | n8n Community Edition | Node-based workflow engine with deep ecosystem node support. |
| **Primary Database** | PostgreSQL 16+ | ACID-compliant relational storage for sessions, runs, and configs. |
| **Vector Memory** | `pgvector` extension | Native vector similarity search in PostgreSQL, avoiding separate vector DB overhead. |
| **Queue / Cache** | Redis (Conditional) | Deployed only when background job concurrency demands queue isolation. |
| **Ingress & TLS** | Caddy / Cloudflare Tunnel | Lightweight reverse proxy with automated ACME TLS and optional zero-trust tunnel. |
| **Tool Protocol** | Model Context Protocol (MCP) | Controlled client/server tool abstraction with whitelisting and sandboxing. |

---

## 3. High-Level Architecture

```mermaid
graph TD
    subgraph Channels ["Ingress & Channels"]
        TG[Telegram Bot]
        WA[WhatsApp Cloud API]
        VOX[Twilio / Exotel Telephony]
        DASH[Nexus Web Dashboard]
    end

    subgraph Perimeter ["Security Perimeter"]
        CF[Cloudflare Tunnel / Caddy Proxy]
        AUTH[Ingress Auth & HMAC Verifier]
    end

    subgraph Core ["Central Orchestration Engine"]
        N8N[n8n Workflow Engine]
        ROUTER[Execution Router]
    end

    subgraph Services ["Nexus Modular Services"]
        MM[AI Model Manager]
        REG[Agent Registry]
        MEM[Memory Service & pgvector]
        MCP[MCP Tool Gateway]
        RECOV[Recovery & Debug System]
    end

    subgraph LLMs ["External AI Providers"]
        OAI[OpenAI]
        ANT[Anthropic]
        GEM[Google Gemini]
        OR[OpenRouter]
        OLL[Ollama - Optional]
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
├── LICENSE                             # Apache 2.0 license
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
- [System Design & Specifications](docs/architecture/system-design.md) — Detailed service blueprints, schemas, routing cascades, and resource profiles.
- [Architectural Decision Records (ADRs)](docs/architecture/technology-decisions.md) — Rationale for all critical technology choices.
- [Implementation Roadmap](docs/architecture/roadmap.md) — Phased milestones from initialization to production release.
- [Threat Model & Security Boundaries](docs/architecture/threat-model.md) — STRIDE security assessment and boundary controls.
- [External Reference Audit Plan](docs/architecture/external-audit-plan.md) — Protocol for auditing and adapting external Claude Code agent libraries.

---

## 6. Safety & Human Approval Rules

1. **Zero Secret Leaks:** No API keys, credentials, or `.env` files containing real secrets may ever be committed.
2. **Non-Destructive Operations:** Automated agents and scripts must never execute destructive commands or drop database tables without reviewed migrations.
3. **Human Gatekeeper for Self-Healing:** The automated recovery system may identify faults, capture logs, and propose fixes in an isolated sandbox, but **must never** apply modifications to production workflows, databases, or infrastructure without explicit human approval.
4. **Delegation Depth Limits:** Sub-agent recursion is strictly capped (default: max 3 levels) to prevent runaway token spend and infinite execution loops.

---

## 7. License

Licensed under the **Apache License, Version 2.0**. See [`LICENSE`](LICENSE) for terms.

# Architectural Decision Records (ADRs) — Nexus Agent Platform

This document captures the foundational Architectural Decision Records governing the design and evolution of the Nexus Agent Platform.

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

## ADR-002: PostgreSQL + pgvector as Unified Relational and Vector Store

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** The platform requires relational data persistence (user accounts, session history, execution logs, billing records) and high-performance vector storage for agent semantic memory and RAG retrieval.
- **Decision:** Utilize **PostgreSQL 16+** with the **`pgvector`** extension as the unified persistence store.
- **Alternatives Considered:**
  - *Separate Vector Database (Pinecone / Qdrant / Milvus):* Introducing a separate vector database adds operational overhead and consumes additional RAM, which directly violates our constrained 12 GB RAM budget.
  - *NoSQL / MongoDB:* Lacks ACID guarantees and strong relational joins needed for billing and audit records.
- **Consequences:** Drastically simplifies operations, backups, and disaster recovery. All relational and vector data resides within a single ACID-compliant database instance, utilizing HNSW indexes for sub-millisecond similarity search within ~2.5 GB of RAM.

---

## ADR-003: Target Infrastructure: Ubuntu 24.04 LTS (ARM64) on Oracle Cloud Always Free

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** To ensure long-term self-hosted sustainability without mandatory recurring cloud hosting fees, the platform must operate reliably on accessible free-tier compute.
- **Decision:** Standardize on **Ubuntu Server 24.04 LTS (ARM64)** deployed on **Oracle Cloud Infrastructure (OCI) Always Free Ampere A1** (up to 2 OCPU, up to 12 GB RAM, 50 GB storage).
- **Alternatives Considered:**
  - *x86_64 Cloud VPS (DigitalOcean / AWS t3/t4g):* Incurs ongoing monthly charges or provides negligible RAM (1–2 GB) unsuitable for containerized orchestration + vector databases.
  - *Local Bare Metal:* Lacks predictable public IP, high-availability power, and automated DNS connectivity for webhooks.
- **Consequences:** All Docker containers, Python runtimes, and binaries must be validated for native `linux/arm64` architecture. Resource usage must be bounded using cgroups to prevent kernel OOM events.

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

## ADR-005: Cloud-First AI Strategy with Optional Local Ollama Support

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Agent tasks require varying degrees of reasoning, from simple intent classification to complex multi-step code synthesis. Local LLMs on ARM64 Ampere A1 (without dedicated GPU) execute slowly and exhaust RAM quickly.
- **Decision:** Prioritize cloud-hosted AI APIs (OpenAI, Anthropic Claude, Google Gemini, OpenRouter) as primary reasoning engines. Support **Ollama** solely as an optional, opt-in integration for lightweight models (e.g., Llama 3.2 3B).
- **Alternatives Considered:**
  - *Local-only LLMs (Mandatory Ollama/vLLM):* Infeasible on 2 OCPU ARM64 without discrete GPU; token generation rates drop below 3 tokens/sec and starve host RAM.
  - *Single-Provider Lock-in (OpenAI only):* High risk of rate limits, billing surprises, and vendor dependency.
- **Consequences:** Ensures snappy, reliable agent performance with massive context windows (up to 2M tokens on Gemini 1.5 Pro) while maintaining total architectural flexibility to run local models when dedicated hardware is available.

---

## ADR-006: Standalone Operator Dashboard Independent of n8n UI

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** n8n provides a visual workflow canvas for workflow authoring, but is not designed as an end-user dashboard for monitoring aggregated token costs, managing agent registries, reviewing telephony call logs, or processing human-in-the-loop approvals.
- **Decision:** Build an independent, lightweight web dashboard (React / Vite + FastAPI backend) communicating with n8n via its documented REST API and webhooks.
- **Alternatives Considered:**
  - *Using n8n UI Exclusively:* Insufficient for role-based operational oversight, cost ledgers, and approval workflows.
  - *Custom Fork of n8n Frontend:* Violates the core tenet of not forking n8n; introduces severe maintenance and upgrade friction.
- **Consequences:** Decouples operational visibility from workflow authoring. Protects non-technical operators from accidentally altering workflow nodes while providing purpose-built approval interfaces.

---

## ADR-007: Mandatory Human-in-the-Loop Gate for Automated Recovery

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** AI-driven automated recovery can diagnose execution failures and propose patches. However, granting autonomous agents unrestricted write access to production workflows or databases introduces immense risk of cascading outages or unintended data corruption.
- **Decision:** Enforce a strict, cryptographic **Human-in-the-Loop (HITL) Gate**. Debugging agents may capture logs, identify root causes, draft diffs, and validate fixes in temporary isolated sandboxes, but **cannot deploy** to production without explicit human authorization.
- **Alternatives Considered:**
  - *Fully Autonomous Self-Healing:* Unacceptable operational risk; hallucinations or subtle logic errors could corrupt production data or lock out operators.
  - *Manual-Only Debugging:* Misses the opportunity for AI-assisted diagnostic triaging and patch preparation.
- **Consequences:** Balances the speed of AI diagnostic triage with the safety of human oversight. All applied recovery actions are cryptographically signed and logged.

---

## ADR-008: Controlled Delegation Protocol for Modular Sub-Agents

- **Status:** Confirmed
- **Date:** 2026-11-21
- **Context:** Complex agent ecosystems (e.g. 50+ specialized personas) can become unmanageable if constructed as a single monolithic orchestrator. Conversely, unconstrained multi-agent delegation risks infinite loops and rapid budget depletion.
- **Decision:** Architect agents as modular sub-workflows invoked via a **Controlled Delegation Protocol** enforcing a strict recursion depth limit (`MAX_DELEGATION_DEPTH=3`), structured input/output schemas, and context pruning.
- **Alternatives Considered:**
  - *Unstructured Autonomous Swarms (AutoGPT style):* High risk of token loops, unpredictable behavior, and difficult debugging.
  - *Single Monolithic Workflow:* Huge file sizes, extreme memory consumption in n8n, and impossible concurrent editing.
- **Consequences:** Clean separation of concerns. Sub-agents can be developed, tested, and updated independently while maintaining deterministic guardrails against runaway execution.

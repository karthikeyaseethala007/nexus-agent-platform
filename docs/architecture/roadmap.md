# Implementation Roadmap — Nexus Agent Platform

The development of the Nexus Agent Platform is structured across seven disciplined phases. Progression to a subsequent phase requires meeting all defined acceptance criteria, passing security verification gates, and validating performance against designated benchmarks.

---

```mermaid
flowchart TD
    P1["Phase 1: Architecture & Repository Foundation\n(CURRENT)"]
    P2["Phase 2: Minimal Day-1 Infrastructure\n(Caddy, n8n, PostgreSQL + pgvector)"]
    P3["Phase 3: AI Engine & Model Manager\n(Logical Aliases, Fallback, Memory Schema)"]
    P4["Phase 4: Communication Gateway\n(Telegram First, WhatsApp/Voice Phased)"]
    P5["Phase 5: Agent Ecosystem & MCP Layer\n(Audit Reference Repo, Sandbox Tools)"]
    P6["Phase 6: Reliability & Debugging Engine\n(Error Monitor, HITL Approval Gate)"]
    P7["Phase 7: Dashboard, Hardening & Release\n(Soak Testing, Benchmarks, v1.0.0 Release)"]

    P1 --> P2
    P2 --> P3
    P3 --> P4
    P4 --> P5
    P5 --> P6
    P6 --> P7
```

---

## Phase 1: Architecture & Repository Foundation
*Status: IN PROGRESS (Revision in progress)*

### Goals & Deliverables
- [x] Establish Git repository structure on `main` branch with clean conventions.
- [x] Create comprehensive `.gitignore` and `.env.example` templates.
- [x] Author core repository governance docs: `README.md`, `LICENSE` (Pending approval), `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`.
- [x] Define System Architecture, Component Responsibility Matrix, and Ingress Data Flows (`docs/architecture/system-design.md`).
- [x] Document Architectural Decision Records ADR-000 through ADR-008 (`docs/architecture/technology-decisions.md`).
- [x] Formulate STRIDE Threat Model & Security Boundaries (`docs/architecture/threat-model.md`).
- [x] Define Structured Audit Protocol for External Agent Reference Repositories (`docs/architecture/external-audit-plan.md`).
- [x] Formulate realistic 2.0 OCPU baseline resource budget and RAM headroom for ARM64 server.

### Exit Criteria
- Complete architectural sign-off and approval from the Project Owner before creating containers or provisioning infrastructure.

---

## Phase 2: Minimal Day-1 Infrastructure
*Status: PENDING APPROVAL*

### Goals & Deliverables
- [ ] Prepare Oracle Cloud Ampere A1 (ARM64) baseline provisioning documentation.
- [ ] Implement production `docker-compose.yml` with strict resource limits (`cgroups` for CPU burst caps and RAM limits).
- [ ] Configure PostgreSQL 16 + `pgvector` container with persistent Docker volumes and initialization DDL.
- [ ] Configure n8n Community Edition container with persistent storage and internal network bridges.
- [ ] Configure Caddy reverse proxy with automated ACME TLS certificate management.
- [ ] Provide optional Cloudflare Tunnel (`cloudflared`) configuration for NAT traversal.
- [ ] Implement automated encrypted database and volume backup scripts with object storage retention.
- [ ] Implement container health check probes.

### Exit Criteria
- Stack boots cleanly via `docker compose up -d` on an Ubuntu 24.04 ARM64 host.
- Total idle memory footprint remains under 4.5 GB active RAM, leaving > 7.0 GB headroom.
- n8n connects securely to PostgreSQL with `pgvector` enabled.
- External HTTPS endpoints terminate cleanly via Caddy or Cloudflare Tunnel.

---

## Phase 3: AI Engine & Model Manager
*Status: PENDING*

### Goals & Deliverables
- [ ] Implement Centralized AI Model Manager service (FastAPI / Pydantic).
- [ ] Implement Logical Capability Aliases (`tier_reasoning`, `tier_fast_chat`, `tier_embedding`, `tier_open_weights`).
- [ ] Add dynamic provider adapters for OpenAI, Anthropic Claude, Google Gemini, and OpenRouter.
- [ ] Implement dynamic model availability and pricing checks against provider endpoints on startup.
- [ ] Build automatic fallback cascade with exponential backoff and jitter.
- [ ] Implement token accounting and real-time USD cost calculation ledger.
- [ ] Deploy initial persistent memory schemas (`semantic_memories`, `conversations`, `messages`).
- [ ] Execute Vector Indexing & Retrieval Benchmark (measure query latency and recall@10 on 10k-50k vectors).

### Exit Criteria
- Multi-provider fallback executes seamlessly during simulated HTTP 429/500 faults.
- Token consumption and financial cost are accurately recorded in PostgreSQL.
- Vector retrieval benchmark meets design target (< 75 ms p95).

---

## Phase 4: Communication Gateway
*Status: PENDING*

### Goals & Deliverables
- [ ] Build Telegram Bot API integration workflow with HMAC webhook validation (Primary initial channel).
- [ ] Implement user session resolution and cross-channel identity mapping.
- [ ] Implement WhatsApp Business Cloud API messaging and media handlers.
- [ ] Implement telephony voice pipeline (Twilio / Exotel webhooks).
- [ ] Integrate Speech-to-Text (STT) and Text-to-Speech (TTS) providers with audio caching.
- [ ] Execute Concurrent Ingress Throughput Benchmark (50 concurrent requests).

### Exit Criteria
- Telegram message round-trip confirmed with conversational memory persistence.
- Voice call initiates, streams audio, transcribes speech, generates agent response, and plays back synthesized voice.

---

## Phase 5: Agent Ecosystem & MCP Integration Layer
*Status: PENDING*

### Goals & Deliverables
- [ ] Execute formal audit of `antifragile-claude-code` reference repository per Phase 1 Audit Plan.
- [ ] Document audit findings, licensing obligations, and commit SHA tracking records.
- [ ] Convert selected agent definitions into declarative Nexus Agent YAML specifications.
- [ ] Build Agent Registry service for agent lifecycle and template management.
- [ ] Implement Model Context Protocol (MCP) gateway with containerized tool sandboxing.
- [ ] Implement per-agent tool whitelisting and JSON-RPC execution audit logging.
- [ ] Implement Controlled Delegation Protocol with `MAX_DELEGATION_DEPTH=3` loop prevention.

### Exit Criteria
- Agents successfully execute approved MCP tools inside sandboxes.
- Unapproved tool invocations are blocked and flagged.
- Sub-agent delegation operates within bounded depth limits.

---

## Phase 6: Reliability & Automated Debugging Engine
*Status: PENDING*

### Goals & Deliverables
- [ ] Build n8n execution failure listener and webhook error handler.
- [ ] Implement diagnostic debugging sub-agent to parse stack traces and error contexts (read-only).
- [ ] Build isolated synthetic testing sandbox to validate proposed patches.
- [ ] Implement cryptographic Human-in-the-Loop (HITL) approval gate (HMAC/Ed25519 token + RBAC).
- [ ] Build privileged Deployment Dispatcher with automated snapshot rollback on probe failure.

### Exit Criteria
- Simulated workflow failure automatically generates a diagnostic report and candidate patch.
- Candidate patch is validated in the sandbox without touching production.
- Patch application is blocked until verified human signature is received.

---

## Phase 7: Web Dashboard, Security Hardening & Release
*Status: PENDING*

### Goals & Deliverables
- [ ] Build standalone Web Dashboard (React/Vite SPA) for system observability.
- [ ] Surface agent registry, execution history, cost analytics, and approval requests.
- [ ] Conduct end-to-end security penetration testing (prompt injection, SSRF, tool sandbox escape).
- [ ] Execute 72-hour sustained soak and memory leak benchmark on ARM64.
- [ ] Complete operational deployment documentation and quickstart guides.
- [ ] Package initial GitHub Release (`v1.0.0-rc1`).

### Exit Criteria
- Zero critical or high vulnerabilities in security audit.
- Platform runs stably within 12 GB RAM envelope under 72-hour continuous synthetic load.
- Operator dashboard provides full observability and one-click approval workflows.

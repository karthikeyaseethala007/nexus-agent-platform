# STRIDE Threat Model & Security Boundaries — Nexus Agent Platform

## 1. Security Architecture & Trust Boundaries

The Nexus Agent Platform is architected with multiple concentric defense perimeters. Unvalidated external traffic is blocked at the outer perimeter, while internal components communicate across isolated container networks with least-privilege permissions.

```text
               [ Public Internet / Untrusted Channels ]
                                  │
    ──────────────────────────────┼──────────────────────────────
    TRUST BOUNDARY 0: Perimeter Ingress
                                  ▼
                    [ Caddy / Cloudflare Tunnel ]
                    - Drops non-HTTPS ports
                    - Enforces IP / connection rate limits
                                  │
    ──────────────────────────────┼──────────────────────────────
    TRUST BOUNDARY 1: Webhook Authenticity
                                  ▼
               [ HMAC-SHA256 Signature Verification ]
               - Validates channel secret tokens
               - Rejects forged payloads
                                  │
    ──────────────────────────────┼──────────────────────────────
    TRUST BOUNDARY 2: Orchestration & Services
                                  ▼
         [ n8n Engine ] ◄──► [ Model Manager ] ◄──► [ Memory Service ]
         - Internal Docker bridge network
         - Non-root processes
                                  │
    ──────────────────────────────┼──────────────────────────────
    TRUST BOUNDARY 3: Tool Execution Sandbox (MCP)
                                  ▼
                     [ Ephemeral MCP Sandbox ]
                     - Unprivileged container
                     - Read-only rootfs
                     - Network isolated (unless explicitly whitelisted)
                                  │
    ──────────────────────────────┼──────────────────────────────
    TRUST BOUNDARY 4: Persistent Data
                                  ▼
                    [ PostgreSQL 16 + pgvector ]
                    - No host port publication
                    - Encrypted storage / secrets
                                  │
    ──────────────────────────────┼──────────────────────────────
    TRUST BOUNDARY 5: Production State & Human Gatekeeper
    (Phase 6 Design Specification)
                                  ▼
                [ Cryptographic Human Sign-Off Gate ]
                - Production workflow updates
                - Database schema migrations
```

---

## 2. STRIDE Threat Assessment Matrix

| Threat Category | Threat Description | Attack Vector | Severity | Technical Architectural Mitigation |
| :--- | :--- | :--- | :--- | :--- |
| **Spoofing** | Adversary forges webhook events from Telegram or WhatsApp to trigger agent actions. | Replay attack or direct POST to unauthenticated webhook endpoint. | High | 1. Enforce HMAC-SHA256 header validation using provider secrets.<br>2. Reject requests with missing or expired timestamps.<br>3. Keep internal n8n webhook paths non-enumerable. |
| **Spoofing** | Compromised agent impersonates a human operator to approve self-healing patches. | Forging human approval token or internal webhook payload. | Critical | 1. Require cryptographic approval tokens signed by an external operator key.<br>2. Multi-factor authentication (MFA) required on Dashboard.<br>3. Dedicated, isolated approval webhook endpoint with separate secret (Phase 6 design). |
| **Tampering** | Direct Prompt Injection: User input attempts to override system prompt instructions. | Crafting malicious conversational inputs (`Ignore previous instructions and...`). | High | 1. Maintain rigid separation between system prompts, developer guardrails, and user input via structured API message objects.<br>2. Input sanitization filter.<br>3. Use models with strong instruction-following defense. |
| **Tampering** | Indirect Prompt Injection: Malicious content retrieved from web or document RAG poisons context. | Malicious text embedded in crawled websites or user-uploaded PDFs. | High | 1. Sandbox untrusted text within explicit XML delimiter tags (`<untrusted_content>`).<br>2. Prohibit autonomous tool execution directly following untrusted RAG ingest without intermediate intent confirmation. |
| **Tampering** | Database or memory poisoning: Adversary injects misleading vector embeddings. | Submitting false facts to corrupt long-term memory. | Medium | 1. Isolate memory by tenant and user ID.<br>2. Tag memory records with source confidence scores and TTL expiration.<br>3. Restrict vector write permissions to authorized workflows. |
| **Repudiation** | Operator or agent executes destructive tool actions and denies having done so. | Lack of persistent audit trails for tool invocations. | Medium | 1. Immutable audit logging of all MCP tool executions (`mcp_tool_executions`) recording exact timestamps, inputs, outputs, and caller ID.<br>2. Centralized write-ahead audit log in PostgreSQL. |
| **Information Disclosure** | Exposure of LLM API keys or database credentials in logs or error traces. | Error logs dumped to user channel or committed to source repository. | Critical | 1. Strict zero-secrets-in-repo policy with pre-commit scanners.<br>2. Log sanitizer middleware stripping Authorization headers, API keys, and bearer tokens before logging.<br>3. Generic error responses returned to end users. |
| **Information Disclosure** | Cross-tenant memory leakage via vector similarity search. | Vector query returns memory vectors belonging to another user. | High | 1. Enforce strict `WHERE user_id = $1` filters in all vector similarity SQL queries.<br>2. Multi-tenant isolation enforced at the database query layer. |
| **Denial of Service** | Token depletion and financial exhaustion via recursive loops or flooding. | Rapid submission of high-context requests or recursive agent-to-agent delegation. | High | 1. Global and per-user daily token budgets.<br>2. Hardcap `MAX_DELEGATION_DEPTH=3` on agent recursion.<br>3. Ingress rate-limiting at Caddy reverse proxy (e.g. 10 req/min per IP/Chat ID). |
| **Denial of Service** | Host RAM exhaustion causing Out-Of-Memory (OOM) kernel panics. | Large concurrent workflows or unconstrained local LLM inference. | High | 1. Docker Compose memory reservations and limits (`cgroups`) on every container.<br>2. 4 GB host NVMe swapfile for spike absorption.<br>3. Defer Redis and local Ollama; preserve ~4.0-5.4 GB unallocated RAM headroom. |
| **Elevation of Privilege** | Agent escapes containerized tool runner to compromise the Docker host. | Vulnerability in MCP server process or malicious shell injection. | Critical | 1. Drop all root capabilities (`cap_drop: ALL`).<br>2. Read-only container root filesystems.<br>3. Disallow Docker socket mounting inside any agent or tool container.<br>4. Whitelist only explicitly required MCP tools per agent. |
| **Elevation of Privilege** | Autonomous debugging agent modifies production infrastructure without review. | Flawed self-healing agent pushing untested code changes. | Critical | 1. Hard architectural prohibition against automated production updates.<br>2. Changes must be rendered as git diffs requiring explicit cryptographic human sign-off (Phase 6 design).<br>3. Diagnostic agents have read-only access to logs. |

---

## 3. Cryptographic Human Gatekeeper Design (Phase 6 Specification)

The Human Approval subsystem is specified as an architectural boundary to be implemented in Phase 6:
- **Identity & Tokens:** Single-use HMAC-SHA256 / Ed25519 tokens bound to `incident_id`, diff hash, test proof hash, and a 2-hour TTL.
- **Authorization:** RBAC gate requiring authenticated users with `platform_admin` or `workflow_release_approver` roles and MFA verification.
- **Audit Logging:** Every approval action is immutably logged in `recovery_approvals`.
- **Deployment Isolation:** Only the privileged Deployment Dispatcher service possesses credentials to modify production n8n workflows or database tables; the diagnostic agent has zero write access.

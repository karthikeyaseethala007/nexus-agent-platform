# Security Policy - Nexus Agent Platform

The Nexus Agent Platform is designed around the principles of **Defense in Depth**, **Least Privilege**, and **Mandatory Human-in-the-Loop** verification for critical operations.

---

## 1. Reporting Security Vulnerabilities

We take security issues seriously. If you discover a security vulnerability in this project:

- **Do NOT create a public GitHub issue.**
- Send a detailed disclosure email to: `security@nexus-agent.internal` (or submit a GitHub Private Vulnerability Report once configured).
- Include:
  - Description of the vulnerability.
  - Proof-of-concept steps or payload.
  - Affected components, services, or workflow templates.
  - Assessment of potential impact.

You will receive an acknowledgment within 48 hours and regular updates until resolution.

---

## 2. Platform Security Boundaries & Rules

### Mandatory Safety Rules

1. **No Production Modification Without Human Approval:**
   Automated debugging and recovery agents are strictly forbidden from modifying production n8n workflows, updating database schemas, executing arbitrary terminal commands, or altering infrastructure configs without explicit human sign-off via cryptographic webhook verification or dashboard approval.
2. **Strict Tool Sandboxing (MCP):**
   Model Context Protocol (MCP) servers and tools must execute inside isolated container runtimes with restricted network and filesystem access. Unrestricted tool access (`bash`, `rm`, unvalidated HTTP clients) is prohibited by default.
3. **Zero Secrets in Source Control:**
   Secrets must be injected exclusively via environment variables or secret vaults. All commits are scanned for high-entropy strings and recognizable API key signatures.
4. **Webhook Authentication:**
   All ingress webhooks (Telegram, WhatsApp, Telephony, Human Approval) must enforce signature verification (HMAC-SHA256) and verify secret tokens before triggering downstream workflow execution.
5. **Prompt Injection & Indirect Injection Defense:**
   External user inputs from public communication channels are treated as untrusted. They are never interpolated directly into raw prompt templates or SQL queries without parameterization and content boundaries.

---

## 3. Supported Versions

| Version | Supported | Notes |
| :--- | :--- | :--- |
| `0.1.x` (Phase 1/2) | Yes | Architectural & Infrastructure Foundation |
| Legacy / Forks | No | Community-supported only |


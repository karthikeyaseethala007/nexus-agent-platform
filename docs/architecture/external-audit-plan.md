# External Reference Audit Plan — Nexus Agent Platform

**Target Repository for Evaluation:**  
`https://github.com/AntifragileTech/antifragile-claude-code`

---

## 1. Audit Purpose & Governance

The reference repository contains a diverse collection of specialized agent personas, prompts, skills, commands, and rules developed for the Claude Code ecosystem.

Our objective is to **systematically audit, evaluate, and selectively adapt** high-value concepts, role taxonomies, and architectural patterns into the **Nexus Agent Platform**.

### Mandatory Rules of Engagement
1. **No Blind Copying:** Never copy files wholesale without inspecting license terms, dependencies, and architectural compatibility.
2. **License & Legal Compliance:** Check the exact repository license, third-party licenses, copyright notices, and attribution obligations before adapting any content.
3. **Commit SHA Immutability:** Any adaptation must record the exact upstream Git commit SHA used as reference in an attribution ledger.
4. **Architectural Translation:** Claude Code agent definitions are CLI-centric and prompt-based; they cannot be executed directly in n8n. All adapted agents must be converted into declarative Nexus Agent YAML specifications and modular n8n sub-workflows.
5. **Least Privilege Tooling:** Claude Code assumes broad local shell/filesystem access. Nexus strictly requires sandboxed Model Context Protocol (MCP) tool assignments.

---

## 2. Structured Audit Methodology

```mermaid
flowchart TD
    A["Step 1: Legal & License Audit\n(Check license, copyright, attribution requirements)"]
    B["Step 2: Technical Paradigm Inspection\n(CLI & prompt structure vs. n8n workflow engine)"]
    C["Step 3: Taxonomy & Role Cataloging\n(Map agents to 12 Nexus platform categories)"]
    D["Step 4: Tool & Privilege Risk Assessment\n(Replace raw shell commands with sandboxed MCP tools)"]
    E["Step 5: Declarative Specification Conversion\n(Generate Nexus YAML specs and n8n sub-workflows)"]
    F["Step 6: Recording & Attribution Ledger\n(Log commit SHA, original author, and adaptation diff)"]

    A --> B --> C --> D --> E --> F
```

---

## 3. Detailed Audit Phases

### Step 1: Legal, Licensing & Attribution Audit
Prior to inspecting or adapting any component:
- Inspect the repository root for `LICENSE`, `LICENSE.md`, `COPYING`, or `NOTICE`.
- Identify the primary SPDX license identifier (e.g., MIT, Apache-2.0, BSD-3-Clause, AGPL-3.0, or proprietary/unlicensed).
- Scan individual subdirectories and files for embedded copyright headers or conflicting third-party licenses.
- Determine specific attribution requirements (e.g., preserving copyright notices, reproducing license texts, documenting state changes).
- Record the exact target commit SHA:
  ```text
  Upstream Repository: https://github.com/AntifragileTech/antifragile-claude-code
  Target Commit SHA:   <RECORD_SHA_HERE>
  SPDX Identifier:     <RECORD_LICENSE_HERE>
  Attribution File:    docs/attribution/EXTERNAL_LICENSES.md
  ```

### Step 2: Technical Paradigm Gap Analysis
Claude Code agents operate under assumptions fundamentally different from the Nexus Agent Platform:

| Dimension | Claude Code Reference Paradigm | Nexus Agent Platform Target Architecture |
| :--- | :--- | :--- |
| **Execution Host** | Local terminal / CLI developer workstation | Self-hosted Linux container on ARM64 server |
| **Orchestration** | Single interactive conversation thread | Event-driven n8n workflow graphs & webhooks |
| **Tool Execution** | Direct local bash execution, file editing | Sandboxed MCP tools with permission whitelisting |
| **Memory Model** | Local context window & project files | PostgreSQL + `pgvector` hybrid semantic memory |
| **Model Assumptions** | Claude 3.5 Sonnet / Claude 3 Opus only | Multi-model (OpenAI, Anthropic, Gemini, OpenRouter) |
| **Human In The Loop** | Interactive CLI terminal confirmation | Cryptographic webhook tokens & web dashboard |

### Step 3: Taxonomy & Role Cataloging
Review all agents in the reference repository and catalog them against the 12 target Nexus categories:
1. **Architecture:** System design, technology evaluation, ADR drafting.
2. **Software Development:** Feature implementation, code refactoring.
3. **Backend Engineering:** API development, database integration, server logic.
4. **Frontend Engineering:** Component design, accessibility, responsive UI.
5. **Database Engineering:** Schema design, SQL optimization, migrations.
6. **Security:** Threat modeling, code audits, dependency scanning.
7. **Testing & QA:** Unit test generation, integration testing, synthetic verification.
8. **DevOps:** Docker configurations, CI/CD pipelines, host provisioning.
9. **Documentation:** Architecture guides, API references, changelogs.
10. **Research:** Information synthesis, paper summarization, competitive analysis.
11. **Operations:** Log monitoring, system health checks, incident triaging.
12. **Debugging:** Execution failure diagnosis, error reproduction, patch validation.

### Step 4: Tool Privilege & Security Assessment
For each candidate agent:
- Identify all tools and system capabilities referenced in its prompt or configuration.
- Flag any references to unrestricted shell execution (`bash`, `sh`, `eval`, `rm -rf`, `sudo`).
- Map raw capabilities to controlled Nexus MCP tools (e.g., replace raw bash file read with `mcp/filesystem:read_file` restricted to approved working directories).
- Disallow any tool that allows arbitrary write access to production configurations without human approval.

### Step 5: Declarative Specification Conversion
Convert selected agents into the standard Nexus Agent specification format:

```text
reference_agent.md (Claude Code)
         │
         ▼
[Nexus Audit & Conversion Engine]
         │
         ├──► agents/<category>/<agent-id>.yaml   (Declarative spec & prompt)
         └──► workflows/core/sub-workflows/<agent-id>.json (Modular n8n sub-workflow)
```

### Step 6: Attribution Ledger Template
Every adapted agent must be recorded in an adaptation ledger:

```markdown
### Agent Adaptation Record: `sec-code-auditor`
- **Source Repository:** `https://github.com/AntifragileTech/antifragile-claude-code`
- **Source File:** `agents/security/code-auditor.md`
- **Source Commit SHA:** `abc123456789...`
- **Original License:** MIT / Apache-2.0
- **Nexus Destination:** `agents/security/sec-code-auditor.yaml`
- **Key Modifications:**
  - Removed local bash execution assumptions.
  - Added MCP `code-analyzer` and `dependency-checker` tool bindings.
  - Configured multi-model fallback (Claude 3.5 Sonnet -> GPT-4o).
  - Enforced `MAX_DELEGATION_DEPTH=2`.
- **Audited By:** Lead Software Architect
- **Audit Date:** YYYY-MM-DD
```

---

## 4. Phase 5 Execution Gate

This audit plan will be executed during **Phase 5 (Agent Ecosystem)** of the project roadmap. 

No agent definitions will be imported, copied, or executed during Phase 1.


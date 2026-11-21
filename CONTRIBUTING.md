# Contributing to Nexus Agent Platform

Thank you for your interest in contributing to the **Nexus Agent Platform**.

This project establishes a robust, production-oriented, open-source AI Agent Platform. To maintain high code quality, security, and resource efficiency on constrained ARM64 environments, all contributors must adhere to the standards outlined below.

---

## 1. Code of Conduct & Core Philosophy

- **Modularity:** Keep components small, decoupled, and reusable. Avoid monolithic single-file orchestrations.
- **Resource Consciousness:** Our reference environment is an Oracle Cloud Always Free Ampere A1 instance (2 OCPU, 12 GB RAM). Every new service, dependency, or query must justify its resource utilization.
- **Security by Default:** Never commit real secrets, bypass authentication, or grant unrestricted tool privileges.
- **Human in the Loop:** Safety-critical actions require human sign-off. Never write automation that silently modifies production infrastructure.

---

## 2. Repository Conventions

### Directory Ownership

| Directory | Ownership & Responsibility | Permitted File Types |
| :--- | :--- | :--- |
| `infrastructure/` | Host provisioning, Docker Compose, Caddy, backup scripts | `.tf`, `.sh`, `.yml`, `.caddy` |
| `services/` | Independent support services (API Gateway, Model Manager, etc.) | `.py`, `.ts`, `.json`, `Dockerfile` |
| `agents/` | Agent definitions, persona prompts, tool assignment specs | `.yaml`, `.json`, `.md` |
| `workflows/` | Exported n8n workflow JSON files organized by channel/domain | `.json` |
| `integrations/` | Client SDK adapters for LLMs and MCP servers | `.py`, `.ts` |
| `database/` | SQL DDL migrations and schema scripts | `.sql` |
| `docs/` | Architecture specs, guides, ADRs, security threat models | `.md` |

### Naming Conventions

- **Directories & Files:** Use lowercase `kebab-case` (e.g., `ai-model-manager`, `system-design.md`).
- **Database Tables & Columns:** Use `snake_case` (e.g., `agent_executions`, `token_count`).
- **Workflow Files:** Prefix with domain and function (e.g., `wf-telegram-router.json`).
- **Environment Variables:** Use `UPPER_SNAKE_CASE` (e.g., `POSTGRES_HOST`).

### Git Commit Conventions

We enforce the **Conventional Commits 1.0.0** specification. Commit messages must be structured as follows:

```text
<type>(<scope>): <short description>

[optional body explaining why and what changed]

[optional footer(s) like Closes #123]
```

**Permitted Types:**
- `feat`: A new user-facing or platform capability.
- `fix`: A bug fix or error mitigation.
- `docs`: Documentation updates or ADR additions.
- `refactor`: Code or workflow refactoring without behavioral change.
- `perf`: Optimizations reducing CPU, RAM, or token usage.
- `test`: Adding or updating test cases.
- `chore`: Build scripts, dependencies, or repository hygiene.
- `security`: Security patches or boundary enforcement.

---

## 3. Pull Request Guidelines

1. **Branch Naming:**
   - Feature: `feat/short-feature-name`
   - Bug fix: `fix/short-fix-name`
   - Documentation: `docs/short-topic`
2. **Pre-Submission Checklist:**
   - [ ] No secrets, real API keys, or production credentials are included.
   - [ ] Code adheres to formatting rules (Ruff/Black for Python, Prettier for TypeScript/JSON).
   - [ ] Docker images specify multi-arch or native `linux/arm64` compatibility.
   - [ ] Documentation and ADRs updated if an architectural decision was introduced.
   - [ ] Changes do not break n8n workflow export compatibility.

---

## 4. Architectural Decision Records (ADRs)

Any substantial architectural change—such as introducing a new database, altering model routing behavior, or adopting a new communication provider—requires an ADR placed in `docs/architecture/technology-decisions.md` before implementation begins.


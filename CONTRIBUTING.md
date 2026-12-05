# Contributing to Nexus Agent Platform

Thank you for your interest in contributing to the **Nexus Agent Platform**.

This project is an evolving, multi-tenant AI Agent Platform and real-time voice runtime. To maintain code quality, strict security boundaries, and resource efficiency on constrained ARM64 environments, all contributors must adhere to the standards outlined below.

---

## 1. Code of Conduct & Core Philosophy

- **Modularity:** Keep components small, decoupled, and reusable. Avoid monolithic single-file orchestrations.
- **Resource Consciousness:** Our target control-plane environment includes Oracle Cloud Ampere A1 (2 OCPU, 12 GB RAM, `linux/arm64`) alongside isolated media-plane nodes. Every new service, dependency, or query must justify its resource utilization.
- **Security by Default:** Never commit real secrets, bypass authentication, or grant unrestricted tool privileges.
- **Human in the Loop:** Safety-critical actions and live provider execution require explicit human authorization. Never write automation that silently modifies production infrastructure or enables live spend.

---

## 2. Actual Repository Structure

The repository currently contains active proof-of-concept / Phase 3B–3C runtime code, declarative infrastructure templates, architecture specifications, and offline test suites:

| Path | Status | Responsibility |
| :--- | :--- | :--- |
| `poc/voice-agent/` | Active PoC & Phase 3B/3C Runtime | Core Python runtime (`src/core/`, `src/speech/`, `src/telephony/`, `src/web/`, `src/voice_engine/`, `src/asr/`), Docker/Compose templates (`docker/`), benchmarks (`benchmarks/`), and package lockfile (`requirements.lock`). |
| `infra/terraform/` | Declarative IaC Templates | Terraform definitions for OCI control plane, Hetzner media plane, network firewalls, backups/KMS, and WireGuard mesh template (`.tf`, `.conf.tpl`). Not applied locally. |
| `docs/` | Active Documentation | Architecture specs & ADRs (`docs/architecture/`), ecosystem & audit docs (`docs/ecosystem/`), and phase verification evidence (`docs/evidence/`). |
| `tests/` | Active Test Suite | Root unit, security, guardrail, and offline qualification test suites (`test_*.py`, `conftest.py`). |
| `poc/voice-agent/tests/` | PoC Test Suite | Voice-agent-specific integration and provider tests. |
| Root files | Project Configuration | `pyproject.toml`, `requirements.txt`, `pytest.ini`, `.env.example`, `LICENSE`, `SECURITY.md`, `CHANGELOG.md`, `README.md`. |

> **Note on Planned Target-Architecture Directories:** Architecture documents under `docs/architecture/` and `README.md` reference future top-level directories (`services/`, `agents/`, `workflows/`, `integrations/`, `database/`, `infrastructure/`). Those directories are **planned target-architecture layout**, not yet materialized at the repository root. Currently, active application code resides under `poc/voice-agent/src/` and infrastructure templates reside under `infra/terraform/`.

---

## 3. Local Setup & Running Offline Tests

### Installing Dependencies

The project requires **Python 3.11+** (tested on Python 3.12–3.14).

```bash
# Option A: Install from root pyproject.toml (includes dev/test extras)
python3 -m pip install -e ".[dev]"

# Option B: Install from requirements.txt
python3 -m pip install -r requirements.txt
```

For reproducible Linux (`amd64` / `arm64`) container builds, `poc/voice-agent/requirements.lock` provides hash-pinned dependencies.

### Running Offline Tests

All unit, security, and guardrail tests are designed to run **offline** with injected mocks (`allow_live_execution=False`):

```bash
# Run offline OpenRouter & budget-enforcement tests
pytest tests/test_phase3c4d_step2i_budget_enforcement.py tests/test_phase3c4c_openrouter_reasoning_accounting.py -v

# Run static deployment & security configuration tests
pytest tests/test_p05_deployment_security_static.py -v
```

> **Live Provider Testing:** Any test or script that connects to live external APIs (OpenRouter, Cartesia, Deepgram, ElevenLabs, LiveKit Cloud, Twilio/Exotel) is **disabled by default** and requires separate explicit operator authorization, out-of-band credential provisioning, and active budget guardrails. Never enable `allow_live_execution=True` in shared commits or default configurations.

---

## 4. Secrets & Environment Files

- **Never commit `.env` files, API keys, private keys, or database credentials.**
- Copy `.env.example` (or `poc/voice-agent/docker/.env.production.example` for container stacks) to a local untracked `.env` file for local experimentation.
- All local `.db` / `.sqlite` / `.sqlite3` artifacts and `.env*` files are excluded via `.gitignore`.

---

## 5. Conventions & Pull Request Guidelines

### Naming & Commit Conventions

- **Files & Docs:** Use lowercase `kebab-case` for markdown/config files and `snake_case` for Python modules and database identifiers.
- **Environment Variables:** Use `UPPER_SNAKE_CASE`.
- **Commits:** Follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, `refactor:`, `perf:`, `test:`, `chore:`, `security:`).

### Pre-Submission Checklist

- [ ] No secrets, real API keys, `.env` files, or private infrastructure keys are included.
- [ ] All relevant offline tests pass without external network calls.
- [ ] `allow_live_execution` remains `False` in default configs and tests.
- [ ] New runtime dependencies are declared consistently in `pyproject.toml` and `requirements.txt`.
- [ ] Documentation and ADRs in `docs/architecture/technology-decisions.md` are updated if an architectural decision is introduced.

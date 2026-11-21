# Changelog

All notable changes to the **Nexus Agent Platform** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Planned
- **Phase 2: Infrastructure & Deployment Automation**
  - Oracle Cloud Ampere A1 (ARM64) provisioning configuration.
  - Production Docker Compose stack with n8n Community Edition, PostgreSQL 16 + pgvector, Caddy, and optional Redis.
  - Automated backup schedules and health monitoring probes.

---

## [0.1.0-alpha.0] - 2026-11-21

### Added
- **Project Foundation & Repository Structure:**
  - Initialized repository on `main` branch with clean layout.
  - Configured secure `.gitignore` preventing credential, container, and secret leaks.
  - Created `.env.example` defining configuration templates for all platform services.
  - Authored Apache 2.0 `LICENSE`, `CONTRIBUTING.md`, and `SECURITY.md`.
- **System Architecture & Design Documentation:**
  - `docs/architecture/overview.md`: Executive summary, high-level Mermaid architecture, and core tenets.
  - `docs/architecture/system-design.md`: 10-section engineering blueprint covering component responsibilities, data flow, AI Model Manager, Agent Registry, MCP integration layer, database schema design, multi-tier security boundaries, server resource budget (2 OCPU / 12 GB RAM), automated recovery lifecycle, and technical risk mitigations.
  - `docs/architecture/technology-decisions.md`: Architectural Decision Records (ADR-001 through ADR-008).
  - `docs/architecture/roadmap.md`: 7-phase implementation roadmap with milestones and exit criteria.
  - `docs/architecture/threat-model.md`: Formal STRIDE threat model with DREAD risk rankings and concrete mitigations.
  - `docs/architecture/external-audit-plan.md`: Structured audit framework for evaluating and adapting external Claude Code agent repositories.


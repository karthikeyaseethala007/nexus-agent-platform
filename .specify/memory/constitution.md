# Nexus Agent Platform Constitution

## Core Principles

### I. Local-Only & Explicit Authorization
- Work strictly locally: no `git push`, no creating or adding new git remotes, and no remote repository operations.
- Do not create git commits, create or switch git branches (including via Spec-Kit `before_specify` hooks), or invoke `.specify/extensions.yml` hooks without explicit user approval.
- Do not install or update packages, tools, or skills without explicit user approval.
- Do not call `gh`, `glab`, `codex`, or outside-review CLIs; browser tools may access `localhost` (`127.0.0.1`) URLs only.

### II. Infrastructure, Database, External Service & Secret Hygiene
- Do not contact external APIs/services, connect to databases, or make paid LLM/TTS/STT/API provider calls without explicit authorization.
- Do not provision infrastructure, start services or containers, create databases, run migrations, or apply schema changes without explicit approval.
- Never run destructive PostgreSQL tests or set `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB` (or `NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS`) without explicit approval.
- Never print, generate, or rotate secrets, and never open secret files.

### III. Non-Negotiable Security Controls
- Never weaken or bypass OIDC `RS256` verification (no `HS*`/`none` fallback, canonical `tenant_id` claim only), fail-closed Redis JTI revocation, or OCI Vault KMS envelope encryption.
- Never weaken or bypass PostgreSQL `FORCE` Row-Level Security (RLS), role separation (`nexus_app`, `nexus_maintenance`, `nexus_admin`), tenant isolation, HITL cryptographic approval gates, or session/egress fencing.

### IV. Test Integrity & Truthful Reporting
- Never skip, weaken, or fake tests or security controls to obtain a pass.
- Report every result truthfully: `BLOCKED` and `NOT_RUN` are never passes, and mocked or offline checks are never claimed as live passes.
- Label all agent-executed results `SELF-VERIFIED` unless verified by an independent reviewer.

### V. Frozen Scope & Write Boundaries
- Feature scope is frozen: no new feature work, Spec-Kit workflow execution, codebase edits, or ignore-file modifications (such as `.gitignore` / `.dockerignore`) without explicit user approval.
- Keep any approved Spec-Kit artifacts within `.specify/` and `specs/` unless explicitly authorized otherwise.

## Additional Constraints & Security Boundaries

- **Authoritative Baseline:** Repository `GEMINI.md` overrides all external, plugin, gstack, and Spec-Kit skills, templates, hooks, and workflows on any conflict.
- **External Acceptance Gates:** Live `postgres` (prod/staging), `redis`, `oci-kms`, `oidc`, `model-manager`, `livekit`, `media-providers`, and `pgvector`/TLS/HA/backup-restore remain separate acceptance gates requiring explicit authorization and prerequisite verification.

## Development Workflow & Verification Gates

- Any approved change must preserve existing comments/docstrings outside the change scope, pass targeted offline regression tests plus the platform-only offline baseline, and pass `gitleaks --redact` before any approved local commit.
- Note that `specs/` at the repository root is tracked by Git unless ignored, whereas `.specify/feature.json` is machine-local and ignored by `.specify/.gitignore` and `.agents/` is ignored by root `.gitignore`.

## Governance

- `GEMINI.md` wins on any conflict with this Constitution or any Spec-Kit artifact.
- Amendments to this Constitution require explicit user approval and must not relax any guardrail in `GEMINI.md`.

**Version**: 0.1.0-draft | **Ratified**: UNRATIFIED (Draft) | **Last Amended**: 2026-12-07

# Step 2L Proposed Release Allowlist
## Phase 3C.4D Step 2L

**Status:** Proposed allowlist only (`NOT STAGED` — no `git add` or commit executed).

| Category | Proposed Paths | Notes |
|----------|----------------|-------|
| **A. Public source and documentation** | `README.md`, `LICENSE` *(owner confirmation pending)*, `SECURITY.md` *(owner contact pending)*, `CONTRIBUTING.md`, `CHANGELOG.md`, `.gitignore`, `pyproject.toml`, `requirements.txt`, `pytest.ini`, `docs/architecture/*.md` *(excl. `phase-3a-*` audit logs/reports)*, `docs/ecosystem/*`, `poc/voice-agent/src/**`, `poc/voice-agent/pyproject.toml`, `poc/voice-agent/pytest.ini`, `poc/voice-agent/requirements.lock`, `poc/voice-agent/README.md`, `poc/voice-agent/ARCHITECTURE.md`, `poc/voice-agent/docker/Dockerfile`, `docker-compose.yml`, `Caddyfile`, `livekit.yaml`, `pgbouncer/`, `postgres/`, `OPERATIONAL-RUNBOOK.md`, `infra/terraform/*.tf`, `infra/terraform/wireguard_mesh.conf.tpl` | Core source, docs, container templates, and IaC templates. |
| **B. Development and test files** | `tests/**`, `poc/voice-agent/tests/**`, `poc/voice-agent/benchmarks/**` | Offline tests (`allow_live_execution=False`). |
| **C. Local-only files (EXCLUDE)** | `.DS_Store`, `docs/.DS_Store`, `docs/evidence/.DS_Store`, `poc/voice-agent/.venv/`, `poc/voice-agent/.opt/`, `*.db*`, `*.sqlite*`, `*.log` | Machine-local environments and runtime artifacts. |
| **D. Environment templates (INCLUDE templates only)** | `.env.example`, `poc/voice-agent/docker/.env.production.example`, `poc/voice-agent/config.example.json`, `infra/terraform/terraform.tfvars.example` | Placeholders only; exclude populated `.env*` and `terraform.tfvars`. |
| **E. Evidence and audit reports (`OWNER_REVIEW_REQUIRED`)** | `docs/evidence/**`, `docs/architecture/phase-3a-*`, `poc/voice-agent/PHASE-*`, `poc/voice-agent/phase-2c-results/**`, `poc/voice-agent/phase-2d-results/**`, `poc/voice-agent/SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md` | Historical evidence containing workstation paths; exclude or sanitize before public release. |
| **F. Sensitive or binary exclusions (EXCLUDE)** | `poc/voice-agent/bin/livekit-server`, root `*.zip`, root `*.sha256`, root `*-manifest.txt`, `nexus_phase_3a_3_1_remediation_bundle.md`, `.env`, `.env.*`, `*.pem`, `*.key`, `*.tfstate*`, `terraform.tfvars`, `*.wav`, `*.pcm`, `*.raw` | Enforced in `.gitignore` (Step 2L). |
| **G. Planned architecture placeholders** | `infrastructure/`, `services/`, `agents/`, `workflows/`, `integrations/`, `database/` | Referenced in `README.md` §4 as target architecture; not materialized at root. |

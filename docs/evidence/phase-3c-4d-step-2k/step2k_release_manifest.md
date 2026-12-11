# Step 2K Proposed First-Release Manifest
## Phase 3C.4D Step 2K

**Status:** Proposed manifest & exclusion list (`NOT STAGED` — no `git add` or commit performed).

---

## A. Proposed Public Release Files
- Root governance & config: `README.md`, `LICENSE` (after owner confirmation), `SECURITY.md` (after owner contact setup), `CONTRIBUTING.md`, `CHANGELOG.md`, `.gitignore`, `pyproject.toml`, `requirements.txt`, `pytest.ini`
- Core architecture docs (after cleaning `file:///Users/...` links in `overview.md` and `technology-decisions.md`): `docs/architecture/overview.md`, `system-design.md`, `technology-decisions.md`, `threat-model.md`, `roadmap.md`, `consolidated-target-architecture.md`, `multi-tenant-data-model.md`, `tenant-isolation-rbac.md`, `unified-runtime-api.md`, `infrastructure-topology.md`, `network-firewall-matrix.md`, `resource-capacity-model.md`, `database-connection-budget.md`, `provider-integration-matrix.md`, `cost-model.md`, `voice-poc-integration-map.md`, `reliability-disaster-recovery.md`, `authentication-and-api.md`, `deployment-security-checklist.md`, `kms-and-encryption-migration.md`, `external-audit-plan.md`
- Ecosystem docs: `docs/ecosystem/*` (`voice-agent-comparison.md` cleaned in Step 2K)
- Active PoC runtime: `poc/voice-agent/src/**`, `poc/voice-agent/pyproject.toml`, `poc/voice-agent/pytest.ini`, `poc/voice-agent/requirements.lock`, `poc/voice-agent/README.md`, `poc/voice-agent/ARCHITECTURE.md`, `poc/voice-agent/docker/Dockerfile`, `docker-compose.yml`, `Caddyfile`, `livekit.yaml`, `pgbouncer/`, `postgres/`, `OPERATIONAL-RUNBOOK.md`
- Declarative IaC templates: `infra/terraform/*.tf`, `infra/terraform/wireguard_mesh.conf.tpl`, `infra/terraform/terraform.tfvars.example`

## B. Development and Test Files
- `tests/*.py`, `tests/conftest.py` (include in public repo for contributor verification)
- `poc/voice-agent/tests/**`, `poc/voice-agent/benchmarks/**` (include for reproducibility; `allow_live_execution=False` by default)

## C. Local-Only or Machine-Specific Files (EXCLUDE from Release)
- `.DS_Store`, `docs/.DS_Store`, `docs/evidence/.DS_Store`
- `poc/voice-agent/.venv/`, `poc/voice-agent/.opt/`, `poc/voice-agent/bin/` (contains compiled `livekit-server` binary — check `.gitignore` before committing!)
- Root `*.zip` bundles (`nexus-phase-*.zip`, `poc/voice-agent/*.zip`), `*-manifest.txt`, `PHASE_3B_2_9*.sha256`, `nexus_phase_3a_3_1_remediation_bundle.md`
- Any local `.db` / `.sqlite` / `.sqlite3` / `.log` / `.wav` / `.pcm` artifacts

## D. Environment Templates (INCLUDE Templates ONLY, EXCLUDE Real `.env`)
- **Include:** `.env.example`, `poc/voice-agent/docker/.env.production.example`, `poc/voice-agent/config.example.json`
- **Exclude:** `.env`, `.env.*`, `poc/voice-agent/docker/.env.production`, `terraform.tfvars`

## E. Evidence and Audit Reports (OWNER REVIEW — Optional Separate Archive or Sanitized Inclusion)
- `docs/evidence/**`, `docs/architecture/phase-3a-*`, `poc/voice-agent/PHASE-*`, `poc/voice-agent/phase-2c-results/**`, `poc/voice-agent/phase-2d-results/**`, `poc/voice-agent/SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md`
- **Rationale:** 119+ evidence files contain workstation paths (`file:///Users/karthikeya.s/...`). Recommend archiving internally or sanitizing paths if published.

## F. Sensitive or Potentially Sensitive Files Requiring Exclusion or Review
- Never include rendered `wireguard_mesh.conf` (only `.tpl`), Terraform `.tfstate` / `.tfvars`, private keys (`*.pem`, `*.key`), or `pgbouncer/userlist.txt` with real hashes.
- **Owner review required:** `poc/voice-agent/bin/livekit-server` binary (should be excluded via `.gitignore`, not committed to Git).

## G. Planned Architecture or Placeholder Directories (DO NOT Represent as Implemented)
- `infrastructure/`, `services/`, `agents/`, `workflows/`, `integrations/`, `database/` referenced in `README.md` §4 (`CONTRIBUTING.md` explicitly marks these as planned target-architecture layout).

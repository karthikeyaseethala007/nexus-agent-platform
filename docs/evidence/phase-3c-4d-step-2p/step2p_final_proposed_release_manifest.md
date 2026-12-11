# Step 2P Final Proposed Release Manifest
## Phase 3C.4D, Step 2P

**Status:** **`RELEASE_MANIFEST_OWNER_APPROVAL_REQUIRED`** *(Proposed only — no archive created, no files staged, not published)*

---

## 1. Proposed Allowlist (`PROPOSED`)

- **Root & Governance:** `README.md` *(license badge pending)*, `LICENSE` *(owner confirmation pending)*, `SECURITY.md` *(owner contact pending)*, `CONTRIBUTING.md`, `CHANGELOG.md`, `.gitignore`, `pyproject.toml`, `requirements.txt`, `pytest.ini`, `.env.example` *(placeholders only)*.
- **Documentation:** `docs/architecture/*.md` *(excluding `phase-3a-*`)*, `docs/ecosystem/*`.
- **Active PoC Runtime, Docker Templates & Tests:** `poc/voice-agent/src/**`, `poc/voice-agent/pyproject.toml`, `poc/voice-agent/pytest.ini`, `poc/voice-agent/requirements.lock`, `poc/voice-agent/README.md`, `poc/voice-agent/ARCHITECTURE.md`, `poc/voice-agent/config.example.json`, `poc/voice-agent/docker/{Dockerfile,docker-compose.yml,Caddyfile,livekit.yaml,.env.production.example,OPERATIONAL-RUNBOOK.md,pgbouncer/,postgres/}`, `tests/**`, `poc/voice-agent/tests/**`, `poc/voice-agent/benchmarks/**`.
- **Declarative IaC Templates:** `infra/terraform/*.tf`, `infra/terraform/wireguard_mesh.conf.tpl`, `infra/terraform/terraform.tfvars.example`.

---

## 2. Exact Exclusion List (`VERIFIED` via `git ls-files` & `git check-ignore -v`)

- **Binaries:** `poc/voice-agent/bin/livekit-server` (untracked, ignored via `.gitignore:139`)
- **Archives & Bundles:** `nexus-phase-*.zip`, `poc/voice-agent/*.zip`, `PHASE_3B_*.sha256`, `nexus-phase-*-manifest.txt`, `nexus_phase_3a_3_1_remediation_bundle.md` (untracked, ignored via `.gitignore:143-147`)
- **Credentials & Env Files:** `.env`, `.env.*` (excl. `.env.example`), `*.pem`, `*.key` (none tracked, ignored via `.gitignore:16-28`)
- **Databases, Logs & Recordings:** `*.db*`, `*.sqlite*`, `*.log`, `*.wav`, `*.pcm`, `*.raw` (none tracked, ignored via `.gitignore:89-104, 140-142`)
- **Terraform State & Local Vars:** `*.tfstate*`, `.terraform/`, `terraform.tfvars` (none tracked, ignored via `.gitignore:132-135`)
- **Local Historical Evidence:** `docs/evidence/**`, `docs/architecture/phase-3a-*`, `poc/voice-agent/PHASE-*`, `poc/voice-agent/phase-*-results/**`, `SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md` (excluded from allowlist pending owner policy)

*(Note: `.gitignore` prevents future staging of untracked files; it does not inspect Git history.)*

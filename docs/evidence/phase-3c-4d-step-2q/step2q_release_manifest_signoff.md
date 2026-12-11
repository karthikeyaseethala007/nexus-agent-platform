# Step 2Q Release Manifest Owner Sign-Off Sheet
## Phase 3C.4D, Step 2Q

**Required Status:** **`RELEASE_MANIFEST_OWNER_APPROVAL_REQUIRED`** *(Proposed only — no archive created, no files staged)*

---

## 1. Exact Proposed Included Paths (`PROPOSED`)

- **Root & Governance:** `README.md` *(license pending)*, `LICENSE` *(owner confirmation pending)*, `SECURITY.md` *(owner contact pending)*, `CONTRIBUTING.md`, `CHANGELOG.md`, `.gitignore`, `pyproject.toml`, `requirements.txt`, `pytest.ini`, `.env.example` *(placeholders only)*.
- **Docs:** `docs/architecture/*.md` *(excluding `phase-3a-*`)*, `docs/ecosystem/*`.
- **Active PoC Runtime, Docker Templates & Tests:** `poc/voice-agent/src/**`, `poc/voice-agent/pyproject.toml`, `poc/voice-agent/pytest.ini`, `poc/voice-agent/requirements.lock`, `poc/voice-agent/README.md`, `poc/voice-agent/ARCHITECTURE.md`, `poc/voice-agent/config.example.json`, `poc/voice-agent/docker/{Dockerfile,docker-compose.yml,Caddyfile,livekit.yaml,.env.production.example,OPERATIONAL-RUNBOOK.md,pgbouncer/,postgres/}`, `tests/**`, `poc/voice-agent/tests/**`, `poc/voice-agent/benchmarks/**`.
- **Declarative IaC Templates:** `infra/terraform/*.tf`, `infra/terraform/wireguard_mesh.conf.tpl`, `infra/terraform/terraform.tfvars.example`.

## 2. Exact Excluded Paths (`VERIFIED` via `git ls-files` & `git check-ignore -v`)

- `poc/voice-agent/bin/livekit-server` (untracked, ignored via `.gitignore:139`)
- `nexus-phase-*.zip`, `poc/voice-agent/*.zip`, `PHASE_3B_*.sha256`, `nexus-phase-*-manifest.txt`, `nexus_phase_3a_3_1_remediation_bundle.md` (untracked, ignored via `.gitignore:143-147`)
- `.env`, `.env.*` (excl. `.env.example`), `*.pem`, `*.key` (none tracked, ignored via `.gitignore:16-28`)
- `*.db*`, `*.sqlite*`, `*.log`, `*.wav`, `*.pcm`, `*.raw` (none tracked, ignored via `.gitignore:89-104, 140-142`)
- `*.tfstate*`, `.terraform/`, `terraform.tfvars` (none tracked, ignored via `.gitignore:132-135`)
- Historical evidence: `docs/evidence/**`, `docs/architecture/phase-3a-*`, `poc/voice-agent/PHASE-*`, `poc/voice-agent/phase-*-results/**`, `SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md` (excluded pending owner policy)

## 3. Gate Status Summary & Remaining Blockers

- **License status:** `LICENSE_OWNER_DECISION_REQUIRED`
- **Dependency legal status:** `LEGAL_REVIEW_REQUIRED`
- **Secret scan status:** `DEDICATED_SECRET_SCAN_NOT_VERIFIED`
- **Historical evidence treatment:** `HISTORICAL_EVIDENCE_POLICY_OWNER_DECISION_REQUIRED`
- **GitHub security reporting:** `GITHUB_SECURITY_REPORTING_OWNER_ACTION_REQUIRED`

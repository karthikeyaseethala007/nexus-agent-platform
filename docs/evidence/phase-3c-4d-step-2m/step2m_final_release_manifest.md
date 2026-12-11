# Step 2M Final Proposed Release Manifest
## Phase 3C.4D Step 2M

**Status:** Proposed manifest (`OWNER_REVIEW_REQUIRED` — no files staged).

---

## 1. Proposed Public Release Allowlist (Tracked & Untracked Status)

| Path | Git Status | Gate / Note |
|---|---|---|
| `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `.gitignore` | Tracked (unstaged edits) | Ready (README license badge awaits owner decision) |
| `LICENSE` | Tracked (unmodified) | **`OWNER_REVIEW_REQUIRED`** (Apache 2.0 text; ADR-000 pending) |
| `SECURITY.md` | Tracked (unstaged edits) | **`OWNER_REVIEW_REQUIRED`** (reporting contact pending) |
| `.env.example` | Tracked (pre-existing user edit) | Placeholders only |
| `pyproject.toml`, `requirements.txt`, `pytest.ini` | Untracked | Ready |
| `docs/architecture/overview.md`, `technology-decisions.md`, `threat-model.md`, `system-design.md`, `roadmap.md`, `external-audit-plan.md` | Tracked | Ready (ADR-000 pending) |
| Other `docs/architecture/*.md` *(excluding `phase-3a-*`)* | Untracked | Ready |
| `docs/ecosystem/*` | Untracked | Ready (`voice-agent-comparison.md` cleaned in Step 2K) |
| `poc/voice-agent/src/**`, `pyproject.toml`, `pytest.ini`, `requirements.lock`, `README.md`, `ARCHITECTURE.md` | Untracked | Ready (runtime code; `requirements.lock` subject to §6 legal review) |
| `poc/voice-agent/docker/{Dockerfile,docker-compose.yml,Caddyfile,livekit.yaml,.env.production.example,OPERATIONAL-RUNBOOK.md,pgbouncer/,postgres/}` | Untracked | Ready (templates only) |
| `poc/voice-agent/config.example.json`, `tests/**`, `poc/voice-agent/tests/**`, `poc/voice-agent/benchmarks/**` | Untracked | Ready (`allow_live_execution=False`) |
| `infra/terraform/*.tf`, `infra/terraform/wireguard_mesh.conf.tpl`, `infra/terraform/terraform.tfvars.example` | Untracked | Ready (declarative templates only) |

---

## 2. Verified Exclusions (Enforced in `.gitignore` & Excluded from Allowlist)

- `poc/voice-agent/bin/livekit-server` (53.7 MB binary) — **Excluded** (`.gitignore:139`)
- Root `*.zip` bundles, `PHASE_3B_*.sha256`, `nexus-phase-*-manifest.txt`, `nexus_phase_3a_3_1_remediation_bundle.md` — **Excluded** (`.gitignore:143-147`)
- `.env`, `.env.*` (except `.env.example`), `*.pem`, `*.key` — **Excluded** (`.gitignore:16-28`)
- `*.db*`, `*.sqlite*`, `*.log`, `*.wav`, `*.pcm`, `*.raw` — **Excluded** (`.gitignore:89-104, 140-142`)
- `*.tfstate*`, `.terraform/`, `terraform.tfvars` — **Excluded** (`.gitignore:132-135`)
- Category E historical evidence (`docs/evidence/**`, `phase-3a-*`, `poc/voice-agent/PHASE-*`, `phase-*-results/**`) — **Excluded pending owner review**
- Planned architecture placeholders (`infrastructure/`, `services/`, `agents/`, `workflows/`, `integrations/`, `database/`) — Not materialized at root; not represented as implemented.

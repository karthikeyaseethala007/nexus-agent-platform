# Step 2N Proposed Release Manifest
## Phase 3C.4D Step 2N

**Status:** **`PROPOSED` — Awaiting Project Owner Approval (`NOT STAGED`)**

---

## 1. Proposed Inclusions (`PROPOSED`)

- **Governance & Root Config:** `README.md` *(license badge pending)*, `LICENSE` *(owner confirmation pending)*, `SECURITY.md` *(owner contact pending)*, `CONTRIBUTING.md`, `CHANGELOG.md`, `.gitignore`, `pyproject.toml`, `requirements.txt`, `pytest.ini`, `.env.example` *(placeholders only)*.
- **Architecture & Ecosystem Docs:** `docs/architecture/*.md` *(excluding `phase-3a-*`)*, `docs/ecosystem/*`.
- **Active PoC Runtime & Tests:** `poc/voice-agent/src/**`, `poc/voice-agent/pyproject.toml`, `poc/voice-agent/pytest.ini`, `poc/voice-agent/requirements.lock`, `poc/voice-agent/README.md`, `poc/voice-agent/ARCHITECTURE.md`, `poc/voice-agent/config.example.json`, `poc/voice-agent/docker/{Dockerfile,docker-compose.yml,Caddyfile,livekit.yaml,.env.production.example,OPERATIONAL-RUNBOOK.md,pgbouncer/,postgres/}`, `tests/**`, `poc/voice-agent/tests/**`, `poc/voice-agent/benchmarks/**`.
- **Declarative IaC Templates:** `infra/terraform/*.tf`, `infra/terraform/wireguard_mesh.conf.tpl`, `infra/terraform/terraform.tfvars.example`.

---

## 2. Verified Exclusions (`VERIFIED` via `git check-ignore -v`)

| Exclusion Category | Verified `.gitignore` Match / Rule | Present in Tree? |
|---|---|---|
| LiveKit server binary (`poc/voice-agent/bin/livekit-server`) | `.gitignore:139:poc/voice-agent/bin/` | Yes (untracked, ignored) |
| ZIP archives (`nexus-phase-*.zip`, `poc/voice-agent/*.zip`) | `.gitignore:143-144` | Yes (untracked, ignored) |
| SHA-256 & manifest bundles (`PHASE_3B_*.sha256`, `nexus-phase-*-manifest.txt`) | `.gitignore:145-146` | Yes (untracked, ignored) |
| Environment files & credentials (`.env`, `.env.*`, `*.pem`, `*.key`) | `.gitignore:16-28` | None present (ignored) |
| SQLite databases & journals (`*.db*`, `*.sqlite*`) | `.gitignore:89-100` | None present (ignored) |
| Logs & audio recordings (`*.log`, `*.wav`, `*.pcm`, `*.raw`) | `.gitignore:104, 140-142` | None present (ignored) |
| Terraform state & local vars (`*.tfstate*`, `.terraform/`, `terraform.tfvars`) | `.gitignore:132-135` (`!terraform.tfvars.example`) | None present (ignored) |
| Historical evidence (`docs/evidence/**`, `phase-3a-*`, `poc/voice-agent/PHASE-*`, `phase-*-results/**`) | Excluded from proposed manifest allowlist | Yes (`OWNER_REVIEW_REQUIRED`) |

# Publication Readiness Checklist
## Phase 3C.4D Step 2J

| Item | Status | Notes |
|------|--------|-------|
| B-01: Remove internal security email & fictional SLA | **RESOLVED (Technical)** / **OWNER PENDING** | `security@nexus-agent.internal` removed; owner must enable GitHub Private Vulnerability Reporting or configure public contact. |
| B-02: Align `CONTRIBUTING.md` with real repo layout | **RESOLVED** | Matches `poc/voice-agent/`, `infra/terraform/`, `docs/`, `tests/`. |
| B-03: Declare `httpx` and `psutil` in dependency files | **RESOLVED** | Added to `pyproject.toml`, `requirements.txt`, `poc/voice-agent/pyproject.toml`; `pip check` clean; PyPI clean install `NOT TESTED`. |
| B-04: Resolve `LICENSE` vs ADR-000 vs `README.md` contradiction | **REMEDIATED (OWNER PENDING)** | `README.md` now states `PENDING PROJECT OWNER CONFIRMATION`; `LICENSE` & ADR-000 untouched pending owner sign-off. |
| G-01: Exclude local DB files in `.gitignore` | **RESOLVED** | `*.db`, `*.sqlite`, `*.sqlite3`, WAL/SHM/journal excluded; `.sql` preserved. |
| G-02: Neutral `README.md` license badge | **RESOLVED** | Updated to `License-Decision Pending`. |
| G-03: Review `infra/terraform/` & add example vars | **RESOLVED** | `terraform.tfvars.example` added; no keys/credentials found. |
| Cartesia Startup pricing reconciliation | **RESOLVED** | Conflicting constants set to `None`/`UNKNOWN`; 4,096 / 81,920 / 20 caps & live-block preserved. |
| Legal review of `psycopg` (`LGPL-3.0-only`) & transitive SBOM | **OWNER / LEGAL PENDING** | Flagged in `third_party_license_audit.md`. |
| Strip local `file:///Users/...` paths in `docs/` & scan Git history | **RECOMMENDED BEFORE PUBLIC RELEASE** | Clean working-tree secret scan; history scan not run. |

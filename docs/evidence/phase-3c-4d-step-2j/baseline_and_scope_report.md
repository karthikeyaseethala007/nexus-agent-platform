# Baseline and Scope Report
## Phase 3C.4D Step 2J – Open-Source Remediation and Cartesia Configuration Correction

**Date:** 2026-11-28  
**Branch:** `main` (`VERIFIED`)  
**Execution Mode:** Offline remediation, static analysis, and testing only (`allow_live_execution=False`).

---

## 1. Pre-Phase Working Tree State (`VERIFIED`)

At baseline inspection before Step 2J edits:
- **Tracked files (`git ls-files`):** 13 files (`.env.example`, `.gitignore`, `CHANGELOG.md`, `CONTRIBUTING.md`, `LICENSE`, `README.md`, `SECURITY.md`, and 6 files in `docs/architecture/`).
- **Pre-existing uncommitted modifications (4 tracked files):**
  - `.env.example` (left untouched by Step 2J)
  - `docs/architecture/overview.md` (left untouched by Step 2J)
  - `docs/architecture/technology-decisions.md` (left untouched by Step 2J — ADR-000 remains `PROPOSED`)
  - `docs/architecture/threat-model.md` (left untouched by Step 2J)
- **Untracked directories/files:** `poc/`, `infra/`, `tests/`, `docs/ecosystem/`, `docs/evidence/`, `pyproject.toml`, `pytest.ini`, `requirements.txt`, `PHASE_3B_2_9*.sha256`, and root `.zip` / `manifest.txt` bundles.

---

## 2. Files Modified in Step 2J

| File | Reason |
|------|--------|
| `SECURITY.md` | B-01: Removed `security@nexus-agent.internal` and unverified 48h SLA; marked reporting channel as pending owner configuration. |
| `CONTRIBUTING.md` | B-02: Rewrote directory conventions to match actual repository tree (`poc/voice-agent/`, `infra/terraform/`, `docs/`, `tests/`) and added offline test/secret instructions. |
| `pyproject.toml` | B-03: Added missing runtime deps (`httpx>=0.28.0,<1.0.0`, `psutil>=7.0.0,<8.0.0`, `fastapi>=0.115.0`) and dev dep (`PyYAML>=6.0.0`). |
| `requirements.txt` | B-03: Synchronized `httpx`, `psutil`, `fastapi`, `PyYAML` with `pyproject.toml`. |
| `poc/voice-agent/pyproject.toml` | B-03: Added `cryptography`, `fastapi`, `httpx`, `psutil`, `psycopg[binary]` to match actual imports. |
| `README.md` | B-04 / G-02: Replaced `Proposed (Pending Approval)` badge with neutral `Decision Pending` badge and clarified `PENDING PROJECT OWNER CONFIRMATION` in §7. |
| `.gitignore` | G-01: Added `*.db`, `*.sqlite`, `*.sqlite3`, `*-wal`, `*-shm`, `*-journal` exclusions without hiding `.sql` schemas/migrations. |
| `infra/terraform/terraform.tfvars.example` | G-03: Added clearly marked placeholder variable template separated from `.tf` definitions. |
| `poc/voice-agent/src/voice_engine/qualification_guardrails.py` | §11: Reconciled Cartesia Startup constants from conflicting `$45`/`$49` and `1M`/`1.25M` to `None`/`UNKNOWN` defaults with configurable fields and fail-closed overage-rate handling. |
| `tests/test_phase3c4d_step2j_oss_and_cartesia_remediation.py` | §15: Added 8 offline unit tests for Step 2J OSS & Cartesia remediation. |

---

## 3. Files Deliberately Left Unchanged

- `LICENSE` (Apache 2.0 text preserved untouched per §7)
- `docs/architecture/technology-decisions.md` (ADR-000 preserved as `PROPOSED (Pending Project Owner Approval)`)
- `.env.example`, `docs/architecture/overview.md`, `docs/architecture/threat-model.md` (pre-existing user edits preserved)
- All 14 protected Phase 3B / frozen Phase 3C.4E files (verified 14/14 SHA-256 match)

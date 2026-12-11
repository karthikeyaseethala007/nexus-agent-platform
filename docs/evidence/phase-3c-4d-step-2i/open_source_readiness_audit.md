# Open-Source Readiness Audit
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**Audit scope:** Limited open-source readiness review for the Nexus Agent Platform repository.  
**Action taken:** Read-only inspection. No files modified. No license changed. No publication.  
**Note:** This review does not constitute legal advice.

---

## 1. BLOCKERS (Must resolve before OSS publication)

### B-01: `SECURITY.md` references private internal email

**File:** `SECURITY.md`  
**Issue:** References `security@nexus-agent.internal` — a private internal domain. External reporters cannot reach this address.  
**Required action:** Replace with a public contact (e.g., a GitHub Security Advisory URL, a public email, or a HackerOne/Bugcrowd program link) before publication.

### B-02: `CONTRIBUTING.md` structure mismatch

**File:** `CONTRIBUTING.md`  
**Issue:** Describes directory structure (`infrastructure/`, `services/`, `agents/`) that does not match the actual repository layout (`poc/voice-agent/`, `infra/`, `src/`). Contributors following this guide will be confused.  
**Required action:** Update `CONTRIBUTING.md` to reflect the actual directory structure before publication.

### B-03: Missing declared dependencies

**Files:** `poc/voice-agent/pyproject.toml`, `requirements.txt`  
**Issue:** `httpx` and `psutil` are imported in production code (`poc/voice-agent/src/`) but are not declared as dependencies in `pyproject.toml` or `requirements.txt`. External contributors performing a fresh install would encounter `ModuleNotFoundError` at runtime.  
**Required action:** Add `httpx` and `psutil` (with version constraints) to the dependency declarations before publication.

### B-04: ADR-000 status mismatch

**File:** `docs/architecture/technology-decisions.md`  
**Issue:** ADR-000 (Apache 2.0 license choice) has status `PROPOSED (Pending Project Owner Approval)` while the `LICENSE` file already contains the full Apache 2.0 text.  
**Required action:** Update ADR-000 status to `ACCEPTED` with the approval date, or align the LICENSE file with the actual decision state, before publication.

---

## 2. GAPS (Should resolve before OSS publication)

### G-01: `.gitignore` does not exclude SQLite/database files

**File:** `.gitignore`  
**Issue:** No explicit exclusion for `*.db` or `*.sqlite`. If a developer runs the application locally, test database files could be accidentally committed.  
**Required action:** Add `*.db`, `*.sqlite`, `*.sqlite3` to `.gitignore`.

### G-02: `README.md` badge shows "Proposed (Pending Approval)"

**File:** `README.md`  
**Issue:** The license badge shows "Proposed (Pending Approval)" which contradicts the existing `LICENSE` file. External users will be uncertain about the project's actual license status.  
**Required action:** Update badge to reflect the confirmed Apache 2.0 license once ADR-000 is accepted.

### G-03: Terraform contains private network CIDRs

**Files:** `infra/terraform/` (Hetzner, OCI, WireGuard configurations)  
**Issue:** Terraform configurations reference private network CIDRs (`10.10.0.0/24`, `10.200.0.0/24`) and WireGuard peer configurations. These are not secrets (no API keys or private keys present), but they reveal internal network topology.  
**Required action:** Consider whether infrastructure topology should be published; at minimum, review and document that these CIDRs do not expose sensitive operational information.

---

## 3. CLEARED (No action required)

| Item | Finding |
|------|---------|
| API keys / credentials in tracked files | **NONE FOUND** — `git ls-files` scan clean. `.env.example` contains only placeholder markers (`<INJECT_...>`) or empty values. |
| Private keys in tracked files | **NONE FOUND** |
| `SECURITY.md` file exists | ✅ Present (content needs update per B-01) |
| `CONTRIBUTING.md` file exists | ✅ Present (content needs update per B-02) |
| `LICENSE` file exists | ✅ Apache 2.0 text present |
| `README.md` exists | ✅ Present |
| Threat model documentation | ✅ `docs/security/threat-model.md` present |
| Docker Compose files in tracked files | None tracked — no Docker Compose defaults to audit |
| Zip bundles in tracked files | Root untracked `.zip` bundles are NOT git-tracked — not a publication concern |

---

## 4. License Considerations

The existing `LICENSE` file is Apache 2.0. See `license_options_mit_vs_apache2.md` for a comparison of MIT vs Apache 2.0 trade-offs relevant to Nexus Agent Platform.

Key dependencies are:
- `livekit` / `livekit-agents` / `livekit-plugins-*` — Apache 2.0 (compatible ✅)
- `pydantic` — MIT (compatible ✅)
- `httpx` — BSD (compatible ✅)
- `pytest` — MIT (compatible ✅)
- PostgreSQL (server) — PostgreSQL License (permissive, compatible ✅)

> [!IMPORTANT] The ADR-000 status discrepancy (B-04) must be resolved before treating Apache 2.0 as the confirmed license for external publication. Consult the project owner.

---

## 5. Summary

| Category | Count |
|----------|-------|
| BLOCKERS | 4 |
| GAPS | 3 |
| CLEARED | 9 |

**OSS readiness status: NOT READY** — 4 blockers must be resolved before publication. No action is taken in this phase; resolution requires a separate operator-authorized change.

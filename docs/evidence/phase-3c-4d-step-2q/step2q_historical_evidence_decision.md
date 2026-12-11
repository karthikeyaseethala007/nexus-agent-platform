# Step 2Q Historical Evidence Decision Sheet
## Phase 3C.4D, Step 2Q

**Approved Policy Status:** **`APPROVED — ALTERNATIVE A (RETAIN LOCALLY; EXCLUDE FROM PUBLIC RELEASE)`** *(Approved by Project Owner on 2026-11-28)*  
**Integrity:** All historical reports remain intact (none deleted, moved, sanitized, or published).

---

## Alternatives for Owner Selection

### Alternative A (Recommended Default): Retain Locally & Exclude from Public Release
- Exclude all Category E files (`docs/evidence/**`, `docs/architecture/phase-3a-*`, `poc/voice-agent/PHASE-*`, `poc/voice-agent/phase-2c-results/`, `phase-2d-results/`, `phase-3a-results/`, `SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md`) from the public release manifest and keep them locally for internal audit.

### Alternative B: Owner-Approved Sanitization & Selective Publication
If the owner elects to publish any historical reports, the following files/groups require review and path/operational sanitization before publication:
- `docs/architecture/phase-3a-*-remediation-report.md`, `phase-3a-2-*-report.md`, `phase-3a-3-4-verification.log` (contain `file:///Users/...` and local `.venv` paths).
- `docs/evidence/phase-3b-2-9*` through `phase-3c-4d-step-2q` (contain `file:///Users/...` paths, local `.venv` paths, and internal operational/account readiness notes).
- `poc/voice-agent/PHASE-*.md`, `phase-2c-results/**`, `phase-2d-results/**`, `phase-3a-results/**`, `SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md` (contain `file:///Users/...` paths, machine telemetry, and superseded PoC snapshots).

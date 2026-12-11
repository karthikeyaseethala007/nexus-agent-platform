# Step 2M Historical Evidence Publication Review
## Phase 3C.4D Step 2M

**Policy:** Historical evidence files are NOT included in the public release allowlist by default (`OWNER_REVIEW_REQUIRED`). No historical evidence was deleted or rewritten.

---

## Classification of Category E Historical Evidence Paths

| Path / Group | Findings | Recommendation (`A/B/C/D`) | Rationale |
|---|---|---|---|
| `docs/architecture/phase-3a-*-remediation-report.md`, `phase-3a-2-*-report.md` | Contain `file:///Users/...` links and internal phase remediation details | **B (Requires sanitization)** or **C (Exclude)** | Useful architectural history if workstation paths are stripped; otherwise exclude. |
| `docs/architecture/phase-3a-3-4-verification.log` | Contains `/Users/...` runtime paths and test environment output | **D (Retain locally for internal audit only)** | Raw local verification log. |
| `docs/evidence/phase-3b-2-9*` through `phase-3c-4e` | 119+ files contain `file:///Users/...` links, local `.venv` paths, and internal operational/account readiness details (e.g., Cartesia plan discussions) | **D (Retain locally for internal audit only)** / **C (Exclude from public release)** | Generated for internal phase gating; contains workstation paths and operational readiness notes. |
| `poc/voice-agent/PHASE-*.md`, `SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md` | Contain `file:///Users/...` paths and historical PoC benchmark snapshots (some superseded by Phase 3B/3C) | **C (Exclude)** or **B (Sanitize)** | Superseded by later phases; exclude to avoid confusing external contributors. |
| `poc/voice-agent/phase-2c-results/`, `phase-2d-results/`, `phase-3a-results/` | Raw JSON profiles, benchmark logs, and machine-specific baseline snapshots | **D (Retain locally for internal audit only)** | Internal benchmark telemetry. |

# Step 2P Historical Evidence Publication Matrix
## Phase 3C.4D, Step 2P

**Status:** **`HISTORICAL_EVIDENCE_POLICY_OWNER_DECISION_REQUIRED`**  
**Integrity:** All historical reports remain intact (none deleted, moved, rewritten, sanitized, or published).

| Path / Group | Recommended Classification | Rationale | Owner Approval Required? |
|---|---|---|---|
| `docs/evidence/**` (Steps 3B.2.9–2P) | **Local-only** *(or **Requires sanitization** if subset published)* | Contains workstation paths (`file:///Users/...`), local `.venv` paths, and internal operational/account notes. | **Yes** |
| `docs/architecture/phase-3a-*` (`*.md`, `verification.log`) | **Local-only** *(or **Requires sanitization**)* | Contains workstation paths and raw local pytest output. | **Yes** |
| `poc/voice-agent/PHASE-*.md`, `SECURITY-REMEDIATION-REPORT.md`, `VERIFICATION-REPORT.md` | **Local-only** | Historical PoC reports with workstation paths; superseded by Phase 3B/3C. | **Yes** |
| `poc/voice-agent/phase-2c-results/`, `phase-2d-results/`, `phase-3a-results/` | **Local-only** | Raw benchmark JSONs and machine-specific telemetry. | **Yes** |

*(Default recommendation: retain locally and exclude from public release until owner approves otherwise.)*

# Nexus Repository Archive Plan & PoC Documentation Review

**Status:** Plan Only (No files moved, deleted, or committed; awaiting confirmation of destination, file list, and backup).
**Verified Baseline Preserved:** `237 passed, 7 skipped` (clean-clone offline baseline prior to Harness 2).

---

## 1. Review of `poc/voice-agent/README.md` and `poc/voice-agent/ARCHITECTURE.md`

| File | Size / Path | Unique Information vs Root Docs (`README.md`, `docs/architecture/overview.md`) | Machine Paths / Secrets | Recommendation |
|---|---|---|---|---|
| `poc/voice-agent/README.md` | 10.7 KB | Contains PoC-local venv setup steps, early 28-test PoC summary, Twilio/Exotel live-calling prerequisite notes, and `2026-11-21` source-level audit/remediation notes. Core platform architecture and current setup are superseded by root [README.md](file:///Users/karthikeya.s/Documents/agent/README.md) and [FINAL_ACCEPTANCE_REPORT.md](file:///Users/karthikeya.s/Documents/agent/docs/FINAL_ACCEPTANCE_REPORT.md). | `0` `/Users/` paths; `gitleaks --redact` `CLEAN` | **ARCHIVE OUTSIDE THE REPOSITORY** (or trim to a short pointer to root `README.md` if a local `poc/voice-agent/README.md` is desired; `pyproject.toml` references `readme = "README.md"`). |
| `poc/voice-agent/ARCHITECTURE.md` | 11.2 KB | Contains an early Phase 2A PoC component & dependency inventory (`2026-11-21`). Superseded by [overview.md](file:///Users/karthikeya.s/Documents/agent/docs/architecture/overview.md), [system-design.md](file:///Users/karthikeya.s/Documents/agent/docs/architecture/system-design.md), and [technology-decisions.md](file:///Users/karthikeya.s/Documents/agent/docs/architecture/technology-decisions.md). | `0` `/Users/` paths; `gitleaks --redact` `CLEAN` | **ARCHIVE OUTSIDE THE REPOSITORY** (keeping it in-repo risks architectural drift against `docs/architecture/*`). |

---

## 2. Archive Candidates & Exact File Scope

### Group A: `docs/evidence/` (`1.9 MB`, `315` files)
- **Contents:** Historical Phase 3B/3C implementation reports, open findings, SFU logs (`*.log`), benchmark metrics (`*.json`), release manifests (`*.sha256`), SBOMs (`sbom_cyclonedx.json`, `sbom_spdx.json`), legal/licensing packets (`phase-3c-4d-step-2p`, `phase-3c-4d-step-2q`), and `docs/evidence/.DS_Store`.
- **Findings:** `gitleaks --redact` `CLEAN` (`~1.33 MB`, `0` leaks), **378** occurrences of `/Users/` machine-specific paths.
- **Unique Items to Preserve Before Archiving:**
  - `docs/evidence/phase-3c-4d-step-2k/sbom_cyclonedx.json` and `sbom_spdx.json`
  - `docs/evidence/phase-3c-4d-step-2p/` & `step-2q/` licensing/legal decision records (`step2q_final_decision.md`, `step2q_license_decision_sheet.md`, `step2p_final_license_decision_record.md`)
  - Already committed in-repo: `docs/FINAL_ACCEPTANCE_REPORT.md`, `docs/REMAINING_WORK.md`, `docs/STAGE_3L_READINESS.md`, and `docs/architecture/*`.

### Group B: Superseded `poc/voice-agent/` Phase & Verification Reports (`7` files, `140 KB` total)
1. `poc/voice-agent/PHASE-2A-IMPLEMENTATION-REPORT.md` (`20 KB`)
2. `poc/voice-agent/PHASE-2A-LOCAL-WEBRTC-VALIDATION.md` (`16 KB`, `3` `/Users/` paths)
3. `poc/voice-agent/PHASE-2A-VERIFICATION-REPORT.md` (`16 KB`, `16` `/Users/` paths)
4. `poc/voice-agent/PHASE-2B-TELEPHONY-VALIDATION.md` (`28 KB`, `16` `/Users/` paths)
5. `poc/voice-agent/PHASE-2B.2-REMEDIATION-REPORT.md` (`24 KB`, `25` `/Users/` paths)
6. `poc/voice-agent/SECURITY-REMEDIATION-REPORT.md` (`16 KB`)
7. `poc/voice-agent/VERIFICATION-REPORT.md` (`20 KB`)
- **Findings:** All `7` files `gitleaks --redact` `CLEAN` (`0` leaks).

---

## 3. Proposed Archive Destination & Execution Procedure (Awaiting Confirmation)
- **Proposed Archive Destination (outside repo):** `/Users/karthikeya.s/Documents/nexus-archive-2026-12-05/`
- **Pre-Move Backup & Verification Steps (only after user confirms destination and file list):**
  1. Create a compressed backup tarball outside the repo covering every confirmed archive candidate:
     `tar -czf /Users/karthikeya.s/Documents/nexus-archive-2026-12-05-backup.tar.gz -C /Users/karthikeya.s/Documents/agent docs/evidence poc/voice-agent/PHASE-*.md poc/voice-agent/SECURITY-REMEDIATION-REPORT.md poc/voice-agent/VERIFICATION-REPORT.md poc/voice-agent/README.md poc/voice-agent/ARCHITECTURE.md`
     *(Note: if `poc/voice-agent/README.md` is archived rather than trimmed to a pointer, update or replace `readme = "README.md"` in `poc/voice-agent/pyproject.toml` before packaging builds.)*
  2. Generate SHA-256 checksums for the backup tarball and manifest of archived paths.
  3. Move (never delete without verified backup) the confirmed files to `/Users/karthikeya.s/Documents/nexus-archive-2026-12-05/`.
  4. Verify `git status` shows only intentionally retained untracked files (Harness 2, GSTACK docs if kept separate).

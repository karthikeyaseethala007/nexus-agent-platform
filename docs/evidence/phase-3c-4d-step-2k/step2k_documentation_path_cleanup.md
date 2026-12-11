# Step 2K Documentation Path Cleanup
## Phase 3C.4D Step 2K

**Method:** `grep -rn` across `docs/`, `README.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`, `poc/`, `infra/` for `file:///Users/`, `/Users/`, `/home/`, `C:\Users\`.  
**Verification basis:** Independently verified via filesystem grep and `git diff`.

---

## 1. Findings & Classification

| Location | Classification | Action Taken |
|----------|---------------|--------------|
| `docs/ecosystem/voice-agent-comparison.md:100` | Genuine public-facing doc link (`file:///Users/karthikeya.s/Documents/agent/docs/ecosystem/voice-agent-cost-model.md`) | **FIXED** → replaced with repo-relative `[docs/ecosystem/voice-agent-cost-model.md](voice-agent-cost-model.md)` |
| `docs/architecture/overview.md:15-30` | Pre-existing user-modified file (`§2` preserve constraint) | **PRESERVED** (flagged for owner cleanup before public release) |
| `docs/architecture/technology-decisions.md:391,393` | Pre-existing user-modified file (`§2` preserve constraint) | **PRESERVED** (flagged for owner cleanup before public release) |
| `docs/architecture/phase-3a-*.md`, `phase-3a-3-4-verification.log` | Historical phase audit/verification reports | **PRESERVED** (audit traceability; exclude or sanitize in release manifest) |
| `poc/voice-agent/PHASE-*.md`, `phase-2c-results/*`, `phase-2d-results/*` | Historical PoC validation/benchmark evidence | **PRESERVED** (audit traceability; exclude or sanitize in release manifest) |
| `docs/evidence/*` (119 files) | Audit evidence reports | **PRESERVED** per §3 ("Do not remove evidence simply because it contains a local path") |
| `poc/voice-agent/docker/Dockerfile:30` | `--home-dir /home/nexus` (Linux container service user) | **NOT A WORKSTATION PATH** — valid container path, preserved |

---

## 2. Limitations

- `overview.md` and `technology-decisions.md` still contain `file:///Users/karthikeya.s/Documents/agent/...` links because §2 prohibits modifying pre-existing user-modified files. Owner must convert these to relative paths prior to public release.

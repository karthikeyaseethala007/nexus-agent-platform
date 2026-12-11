# Step 2L Baseline and Scope Report
## Phase 3C.4D Step 2L – Release Blocker Closure

**Inspection scope:** Repository root, Git state, pre-existing user modifications, and 14 protected/frozen files.  
**Methods:** `git rev-parse HEAD`, `git diff --cached --name-only`, `git diff --name-only`, `shasum -a 256`.

---

## 1. Baseline State (`VERIFIED`)

| Item | Observed Value |
|------|----------------|
| Branch | `main` |
| Commit | `d160db9e98c1e9b62e28a829eda0de1ca5f36b8c` (matches Step 2K baseline) |
| Staged files | None (`git diff --cached` empty) |
| Pre-existing user modifications | `.env.example`, `docs/architecture/overview.md`, `docs/architecture/technology-decisions.md`, `docs/architecture/threat-model.md` |
| Protected/frozen SHA-256 hashes | **14/14 MATCH** |

---

## 2. Changes Made in Step 2L

- `docs/architecture/overview.md` (lines 15–30): Narrowly replaced 16 `file:///Users/...` links with repo-relative links; all surrounding user text preserved.
- `docs/architecture/technology-decisions.md` (lines 391, 393): Narrowly replaced 2 `file:///Users/...` links with repo-relative links; ADR-000 (`PROPOSED`) and all surrounding user text preserved.
- `.gitignore`: Added exclusion rules for `poc/voice-agent/bin/`, `*.tfstate*`, `.terraform/`, `terraform.tfvars` (keeping `!terraform.tfvars.example`), `*.wav`/`*.pcm`/`*.raw`, and root `.zip`/`.sha256`/`-manifest.txt` bundles.
- `docs/evidence/phase-3c-4d-step-2l/*`: Created 10 Step 2L evidence reports.

## 3. Files Deliberately Left Unchanged

`LICENSE`, `README.md`, `SECURITY.md`, `CONTRIBUTING.md`, `.env.example`, `docs/architecture/threat-model.md`, `pyproject.toml`, `requirements.txt`, `poc/voice-agent/pyproject.toml`, all 14 protected/frozen files, and Git index/commits/tags.

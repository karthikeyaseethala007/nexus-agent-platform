# Step 2K Baseline and Scope Report
## Phase 3C.4D Step 2K – Open-Source Release Preparation

**Date:** 2026-11-28  
**Verification basis:** Independently verified via local `git` CLI and `shasum -a 256`.

---

## 1. Git Repository State at Baseline

| Item | Observed Value |
|------|----------------|
| Branch | `main` |
| HEAD Commit | `d160db9e98c1e9b62e28a829eda0de1ca5f36b8c` (`d160db9`) |
| Reachable Commits | 2 (`eaacd1e`, `d160db9`) |
| Local Tags | None |
| Staged Changes (`git diff --cached`) | None (index untouched) |
| Pre-existing User Modifications (preserved untouched) | `.env.example`, `docs/architecture/overview.md`, `docs/architecture/technology-decisions.md`, `docs/architecture/threat-model.md` |
| Step 2J Unstaged Modifications | `.gitignore`, `CONTRIBUTING.md`, `README.md`, `SECURITY.md` |
| Untracked Assets | `poc/`, `infra/`, `tests/`, `docs/ecosystem/`, `docs/evidence/`, `pyproject.toml`, `pytest.ini`, `requirements.txt`, `PHASE_3B_2_9*.sha256`, root `.zip`/`.txt` bundles |

---

## 2. Scope & Boundaries Observed

- **Changed in Step 2K:** `docs/ecosystem/voice-agent-comparison.md` (line 100 repo-relative link fix) and new evidence/SBOM files under `docs/evidence/phase-3c-4d-step-2k/`.
- **Not changed:** `LICENSE`, ADR-000 (`docs/architecture/technology-decisions.md`), `README.md`, `SECURITY.md`, `.env.example`, `docs/architecture/overview.md`, `docs/architecture/threat-model.md`, all 14 protected/frozen files, Git index/commits/tags.
- **Limitations:** No external network access; no external scanner (`gitleaks`/`trufflehog`) or SBOM CLI (`cyclonedx-py`/`syft`) installed.

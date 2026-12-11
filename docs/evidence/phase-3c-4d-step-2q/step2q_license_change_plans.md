# Step 2Q Authorized License Change Plans (NOT EXECUTED)
## Phase 3C.4D, Step 2Q

**Execution Status:** **NOT EXECUTED** — awaiting explicit project owner selection.

---

## Plan A: If Owner Approves Option A (Confirm Apache-2.0)

- **Exact files affected:** `docs/architecture/technology-decisions.md` (ADR-000), `README.md` (badge & §7).
- **Exact intended changes:** Update ADR-000 status from `PROPOSED (Pending Project Owner Approval)` to `Confirmed` with approval date/source; update `README.md` badge to `Apache-2.0` and §7 to reflect confirmed Apache License 2.0.
- **Files that must remain untouched:** `LICENSE` (already Apache-2.0), all 14 protected/frozen files, `pyproject.toml`, `requirements.txt`, `poc/voice-agent/src/**`.
- **Validation commands:** `poc/voice-agent/.venv/bin/python -m pytest tests/test_phase3c4d_step2j_oss_and_cartesia_remediation.py -v` (updating the README badge assertion if applicable), `git diff --check`, 14 protected hashes.
- **Rollback considerations:** `git checkout -- docs/architecture/technology-decisions.md README.md` (only if owner revokes before commit).
- **Expected evidence after execution:** Updated ADR-000 & README diff, passing validation log, hash check.

---

## Plan B: If Owner Approves Option B (Select MIT)

- **Exact files affected:** `LICENSE`, `docs/architecture/technology-decisions.md` (ADR-000), `README.md` (badge & §7).
- **Exact intended changes:** Replace `LICENSE` with standard MIT License text; update ADR-000 to record MIT selection with approval date/source; update `README.md` badge to `MIT` and §7 to reflect MIT License.
- **Files that must remain untouched:** All 14 protected/frozen files, `poc/voice-agent/src/**`, `requirements.lock`.
- **Validation commands:** `git diff --check`, `pytest` suite (updating Step 2J license text test for MIT), 14 protected hashes.
- **Rollback considerations:** `git checkout -- LICENSE docs/architecture/technology-decisions.md README.md` prior to commit.
- **Expected evidence after execution:** Updated `LICENSE`, ADR-000, `README.md` diff, passing validation log, hash check.

---

## Plan C: If Owner Selects Option C (Defer)

- **Exact files affected:** None.
- **Exact intended changes:** None — preserve `LICENSE` (Apache-2.0), ADR-000 (`PROPOSED`), and `README.md` (`Decision Pending`).
- **Files that must remain untouched:** Entire repository.
- **Validation commands:** `git status`, `git diff --check`.
- **Rollback considerations:** N/A (no changes).
- **Expected evidence after execution:** Decision log recording deferral and maintaining public-release block.

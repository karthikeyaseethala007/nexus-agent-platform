# Step 2Q GitHub Security Owner Checklist
## Phase 3C.4D, Step 2Q

**Required Status:** **`GITHUB_SECURITY_REPORTING_OWNER_ACTION_REQUIRED`**

---

## Current State (`VERIFIED`)

- `git remote -v` is empty (no GitHub remote configured; none created).
- `SECURITY.md` contains no internal email or fabricated SLA, and marks the reporting channel as pending owner configuration.

## Owner Checklist (Before Public Announcement)

1. **GitHub repository creation/connection:** Create or connect the target GitHub repository remote.
2. **Private Vulnerability Reporting:** Enable in **Settings → Code security and analysis**.
3. **Security contact:** Configure a monitored security contact (GitHub Security Advisories and/or dedicated alias) and update `SECURITY.md`.
4. **Primary & backup triage ownership:** Assign named maintainers.
5. **Response-time objectives:** Define realistic acknowledgment and disclosure SLAs before publishing them.
6. **Reporting-path testing:** Test submission from a non-maintainer account and archive evidence.

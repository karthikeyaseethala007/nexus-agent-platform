# Step 2P GitHub Security Readiness Checklist
## Phase 3C.4D, Step 2P

**Status:** **`GITHUB_SECURITY_REPORTING_OWNER_ACTION_REQUIRED`**

---

## Current State (`VERIFIED`)

- `git remote -v` is empty (no GitHub repository/remote configured; none created).
- `SECURITY.md` contains no internal email and no fabricated SLA, and marks the reporting channel as pending owner configuration.

## Configuration & Verification Checklist

1. Create/connect GitHub repository remote (owner action).
2. Enable **Private Vulnerability Reporting** in GitHub **Settings → Code security and analysis**.
3. Configure a monitored security contact and assign primary/backup triage owners.
4. Define vulnerability handling workflow, advisory handling, and realistic response-time objectives.
5. Update `SECURITY.md` with the verified reporting channel.
6. Execute a non-maintainer reporting-path test and archive evidence before public announcement.

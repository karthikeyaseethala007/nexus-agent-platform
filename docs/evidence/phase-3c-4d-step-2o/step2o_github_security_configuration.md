# Step 2O GitHub Security Configuration Checklist
## Phase 3C.4D, Step 2O

**Required Result:** **`GITHUB_SECURITY_REPORTING_OWNER_ACTION_REQUIRED`**

---

## Distinction of States (`VERIFIED`)

- **Documentation prepared locally:** `SECURITY.md` removes `security@nexus-agent.internal` and unverified SLAs, and marks the reporting channel as pending owner configuration.
- **GitHub configuration not performed:** `git remote -v` is empty; no GitHub remote or repository settings were created or modified.
- **Reporting path not tested:** No external reporting test has been executed.

## Owner Configuration Checklist

1. Create/connect the target GitHub repository remote (owner action).
2. Enable **Private vulnerability reporting** under **Settings → Code security and analysis**.
3. Configure a monitored security contact (GitHub Advisories and/or dedicated alias).
4. Assign primary and backup triage owners.
5. Define vulnerability response process, advisory handling, and realistic response-time targets.
6. Update `SECURITY.md` with the confirmed reporting path.
7. Test the reporting path from a non-maintainer account before public announcement.

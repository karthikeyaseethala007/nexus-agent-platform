# Step 2L GitHub Security Reporting Owner Checklist
## Phase 3C.4D Step 2L

**Status:** `OWNER_CONFIGURATION_REQUIRED`  
**Verified Baseline:** `SECURITY.md` contains no internal email (`security@nexus-agent.internal` removed) and no fictional SLA. Private Vulnerability Reporting is NOT enabled or claimed.

---

## Owner Enablement Checklist

1. **GitHub Private Vulnerability Reporting availability:** Confirm repository hosting plan/visibility on GitHub supports Private Vulnerability Reporting.
2. **Repository-level enablement:** In GitHub **Settings → Code security and analysis**, enable **Private vulnerability reporting**.
3. **Security contact ownership:** Designate a named maintainer/security owner for incoming advisories.
4. **Monitored reporting channel:** Confirm monitoring of GitHub Security Advisories (and optionally configure a dedicated public security email alias if desired).
5. **Triage responsibility:** Assign primary and backup triage maintainers.
6. **Response expectations:** Define a realistic acknowledgment/triage target before publishing any SLA in `SECURITY.md`.
7. **Disclosure coordination:** Document embargo, patching, and CVE coordination steps in `SECURITY.md`.
8. **Reporting-path test:** Test with a non-maintainer account that **Security → Advisories → Report a vulnerability** is visible and functional before public announcement.

# Step 2K Security Reporting Setup Guide
## Phase 3C.4D Step 2K

**Gate Status:** `OWNER_CONFIGURATION_REQUIRED`  
**Current State (`VERIFIED`):** `SECURITY.md` contains no internal email (`security@nexus-agent.internal` removed) and no fictional SLA. Private Vulnerability Reporting has NOT been enabled or claimed.

---

## Owner Setup Checklist (Prior to Public Announcement)

1. **Enable GitHub Private Vulnerability Reporting:**
   - In GitHub repository **Settings → Code security and analysis**, enable **Private vulnerability reporting** (if supported by repository visibility/plan).
2. **Configure Dedicated Public Security Contact:**
   - Provision a monitored public security alias (e.g., managed mailbox or security portal) if an email channel is desired alongside GitHub Advisories.
3. **Assign Ownership & Realistic SLA:**
   - Designate a primary triage owner and backup maintainer.
   - Set a realistic acknowledgment target (do not publish an SLA until staffing supports it).
4. **Define Disclosure & Embargo Process:**
   - Document triage, severity assessment, patch coordination, CVE request (via GitHub Advisory), and coordinated disclosure timeline.
5. **Update `SECURITY.md`:**
   - Replace the "Pending Owner Configuration" notice with the verified active reporting URL/contact and confirmed triage process.
6. **Test the Reporting Path:**
   - Verify an external/non-maintainer account can view the **Security → Advisories → Report a vulnerability** button (or reach the configured contact) before announcing public release.

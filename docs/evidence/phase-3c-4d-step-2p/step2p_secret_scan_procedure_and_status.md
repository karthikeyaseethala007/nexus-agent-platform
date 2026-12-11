# Step 2P Secret Scan Procedure and Status
## Phase 3C.4D, Step 2P

**Status:** **`DEDICATED_SECRET_SCAN_NOT_VERIFIED`**

---

## 1. Scanner Availability (`VERIFIED`)

- `gitleaks`, `trufflehog`, and `detect-secrets` are **not installed** locally; none were installed from the network.
- Step 2K's 2-commit regex scan (0 hits) remains **limited secondary evidence only** and does not establish secret clearance.

---

## 2. Reproducible Owner-Run Offline Scan Procedure

1. Install an approved scanner out-of-band (e.g., `gitleaks` or `trufflehog`).
2. Run offline against tracked files, working tree, reachable history, and unreachable Git objects:
   ```bash
   # Gitleaks (redacted output)
   gitleaks detect --source . --redact --verbose --report-format json --report-path gitleaks-report.json
   # TruffleHog (local offline git history)
   trufflehog git file://. --no-verification --json > trufflehog-report.json
   # Unreachable objects check
   git fsck --unreachable --no-reflogs
   ```
3. **Redaction & remediation:** Never print or commit raw secret values. If any confirmed credential is found: redact in reports, rotate/revoke out-of-band, rewrite history only under explicit owner direction, and re-scan before release.

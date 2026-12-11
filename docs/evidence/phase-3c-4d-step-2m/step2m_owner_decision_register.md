# Step 2M Owner Decision Register
## Phase 3C.4D Step 2M

| Decision | Current State | Evidence Available | Required Owner Action |
|---|---|---|---|
| **Project license** | `LICENSE_DECISION_PENDING` | `LICENSE` (Apache 2.0 text), ADR-000 (`PROPOSED`), `step2m_license_owner_decision.md` | Explicitly confirm Apache-2.0, select MIT, or defer. |
| **Dependency legal review** | `LEGAL_REVIEW_REQUIRED` | SBOMs + `step2m_third_party_legal_review_register.md` (`psycopg*` `LGPL-3.0-only`, `crc32c` `LGPL-2.1-or-later`, `certifi` `MPL-2.0`, `livekit-local-inference` `MODEL_LICENSE`, `NOASSERTION` pkgs) | Obtain qualified legal review for source & Docker distribution. |
| **GitHub security reporting** | `OWNER_CONFIGURATION_REQUIRED` | `SECURITY.md` + `step2m_security_reporting_owner_decision.md` | Enable Private Vulnerability Reporting, assign contact/triage owners, set realistic SLA, test path. |
| **Historical evidence** | `OWNER_REVIEW_REQUIRED` | `step2m_historical_evidence_publication_review.md` | Approve exclusion (recommended) or direct sanitization of Category E reports. |
| **Final release manifest** | `OWNER_REVIEW_REQUIRED` (Proposed) | `step2m_final_release_manifest.md` + Step 2L exclusion audit | Approve exact public release file list prior to any staging/commit. |
| **Dedicated Git history scan** | `DEDICATED_SECRET_SCAN_NOT_VERIFIED` | `step2m_dedicated_secret_scan.md` (secondary 2-commit regex scan: 0 hits) | Run `gitleaks` or `trufflehog` locally and archive redacted scan output. |

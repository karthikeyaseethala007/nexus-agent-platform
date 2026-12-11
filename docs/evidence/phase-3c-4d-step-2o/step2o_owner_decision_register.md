# Step 2O Owner Decision Register
## Phase 3C.4D, Step 2O

| Decision | Current Status | Previous Status (Step 2N) | Required Action | Decision Owner | Evidence Required for Closure | Local? | Missing Explicit Auth? |
|---|---|---|---|---|---|---|---|
| **Project license** | `LICENSE_OWNER_DECISION_REQUIRED` | `OWNER DECISION REQUIRED` | Explicitly select Apache-2.0, MIT, or defer; update ADR-000 & `README.md` (and `LICENSE` if MIT) | Project owner | Signed/recorded owner decision + updated ADR-000 & `README.md` | Yes (once authorized) | **Yes** |
| **Dependency legal review** | `LEGAL_REVIEW_REQUIRED` | `BLOCKED` (Legal Review Pending) | Obtain qualified legal review of `LGPL-3.0-only`, `LGPL-2.1-or-later`, `MPL-2.0`, `MODEL_LICENSE`, and `NOASSERTION` pkgs | Qualified legal reviewer | Written legal clearance / mitigation instructions | **No** (external counsel) | **Yes** |
| **Dedicated secret scan** | `DEDICATED_SECRET_SCAN_NOT_VERIFIED` | `OPEN` / `NOT VERIFIED` | Install & run `gitleaks`, `trufflehog`, or `detect-secrets` locally offline | Security owner | Redacted scanner report covering tracked files, reachable history, and unreachable objects | Yes (once scanner installed) | **Yes** |
| **GitHub security reporting** | `GITHUB_SECURITY_REPORTING_OWNER_ACTION_REQUIRED` | `OWNER DECISION REQUIRED` | Configure GitHub remote, enable Private Vulnerability Reporting, assign contact/triage owners, set SLA, test path | Repository owner | GitHub settings confirmation + updated `SECURITY.md` + reporting-path test evidence | **No** (GitHub remote/UI) | **Yes** |
| **Historical evidence policy** | `HISTORICAL_EVIDENCE_POLICY_OWNER_DECISION_REQUIRED` | `OWNER DECISION REQUIRED` | Approve local retention/exclusion of Category E files or direct sanitization | Project owner | Explicit written owner approval of Category E policy | Yes (once authorized) | **Yes** |
| **Release manifest** | `RELEASE_MANIFEST_OWNER_APPROVAL_REQUIRED` | `OWNER DECISION REQUIRED` | Explicitly approve exact public release allowlist and exclusion list | Project owner | Explicit written owner approval of exact manifest paths | Yes (once authorized) | **Yes** |

# Step 2Q Owner Decision Register
## Phase 3C.4D, Step 2Q

| Gate | Current Status | Exact Decision Needed | Evidence Available | Missing Evidence | Responsible Party | Approval Required | Decision Made? |
|---|---|---|---|---|---|---|---|
| **1. Project license** | `APPROVED (Apache-2.0)` | Select Option A (Apache-2.0), Option B (MIT), or Option C (Defer) | `LICENSE` (Apache-2.0 text unchanged), ADR-000 (`Confirmed`), `README.md` (`Apache-2.0`) | None (closed) | Project owner | Owner authorization received 2026-11-28 | **Yes (Apache-2.0)** |
| **2. Third-party dependency legal review** | `LEGAL_REVIEW_REQUIRED` | Legal clearance or mitigation instructions for 9 flagged deps | Pinned versions, `.dist-info` texts, `MODEL_LICENSE`, `requirements.lock`/`Dockerfile` mapping | Written legal opinion | Qualified legal counsel | Legal sign-off | **No** |
| **3. Dedicated secret scan** | `DEDICATED_SECRET_SCAN_NOT_VERIFIED` | Authorize & run `gitleaks`/`trufflehog`/`detect-secrets` locally offline | Secondary 2-commit regex scan (0 hits); scanner absence confirmed | Redacted scanner report | Security owner | Security owner execution | **No** |
| **4. GitHub security reporting** | `GITHUB_SECURITY_REPORTING_OWNER_ACTION_REQUIRED` | Create/connect remote, enable PVR, assign contact/triage owners, set SLA, test path | Local `SECURITY.md`; `git remote -v` empty | GitHub settings & path-test evidence | Repository owner | Owner configuration | **No** |
| **5. Historical evidence publication policy** | `APPROVED (Alternative A)` | Select Alternative A (exclude/retain locally) or Alternative B (sanitized subset) | Step 2P/2Q publication matrix; historical evidence retained locally & excluded from public manifest | None (closed) | Project owner | Owner authorization received 2026-11-28 | **Yes (Alternative A)** |
| **6. Release manifest approval** | `RELEASE_MANIFEST_OWNER_APPROVAL_REQUIRED` | Approve exact allowlist & exclusion list | Reconciled allowlist/exclusion audit (`ZERO EXCLUDED FILES TRACKED`, `.gitignore` verified) | Explicit owner sign-off | Project owner | Written owner approval | **No** |

# Step 2K License Owner Decision Note
## Phase 3C.4D Step 2K

**Current State (`VERIFIED` — preserved untouched):**
- `LICENSE` contains Apache License 2.0 text.
- `docs/architecture/technology-decisions.md` (ADR-000) remains `PROPOSED (Pending Project Owner Approval)`.
- `README.md` displays a neutral `License-Decision Pending` badge and `PENDING PROJECT OWNER CONFIRMATION`.

---

## Apache 2.0 vs. MIT Comparison (Informational Only — Not Legal Advice)

| Dimension | Apache License 2.0 (Proposed in ADR-000) | MIT License (Alternative) |
|-----------|------------------------------------------|---------------------------|
| **Patent grant & termination** | Explicit contributor patent grant + express patent retaliation/termination clause if a licensee initiates patent litigation against the software. | No explicit patent grant and no express patent termination clause. |
| **Attribution & notices** | Requires retaining copyright/license notices, preserving any `NOTICE` file, and stating significant changes made to modified files. | Requires retaining copyright notice and permission notice in copies or substantial portions. |
| **Modification & redistribution** | Permissive; allows commercial use, modification, distribution, and sublicensing. | Permissive; allows commercial use, modification, distribution, and sublicensing. |
| **Contributor expectations** | Clearer patent-licensing terms for enterprise contributors; aligns with `livekit`, `livekit-agents`, and `livekit-plugins-*` (all `Apache-2.0` per `.dist-info` metadata). | Minimal friction for small/individual contributors due to single-page brevity. |
| **Practical adoption** | Standard for enterprise/cloud-native AI infrastructure projects. | Universal, minimal legal overhead for simple libraries. |
| **Third-party dependency licensing** | Separate issue: choosing Apache 2.0 or MIT for Nexus's own code does not alter third-party obligations (such as `psycopg` `LGPL-3.0-only` or n8n's Sustainable Use License for external orchestration). | Same: third-party obligations must be evaluated separately. |

---

`PROJECT OWNER DECISION REQUIRED: Confirm Apache-2.0, select MIT, or defer the license decision.`

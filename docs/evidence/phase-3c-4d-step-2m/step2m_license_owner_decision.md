# Step 2M License Owner Decision Record
## Phase 3C.4D Step 2M

**Status:** **`LICENSE_DECISION_PENDING`**  
**Current Repository State (`VERIFIED` — preserved untouched):**
- `LICENSE` contains Apache License 2.0 text.
- `docs/architecture/technology-decisions.md` (ADR-000) remains `PROPOSED (Pending Project Owner Approval)`.
- `README.md` retains `License-Decision Pending` badge and `PENDING PROJECT OWNER CONFIRMATION`.

---

## Owner Decision Options (Informational Comparison — Not Legal Advice)

| Dimension | Option A: Confirm Apache-2.0 *(ADR-000 recommendation)* | Option B: Select MIT | Option C: Defer Decision |
|---|---|---|---|
| **Patent provisions** | Explicit contributor patent grant + express patent termination on patent litigation. | No explicit patent grant or termination clause. | No license finalized; public release blocked. |
| **Attribution & notices** | Must retain copyright/license notices, preserve `NOTICE` (if any), and mark modified files. | Must retain copyright and permission notice. | N/A |
| **Redistribution & modification** | Permissive (commercial use, modification, sublicensing permitted). | Permissive (commercial use, modification, sublicensing permitted). | Public redistribution not authorized. |
| **Contributor expectations** | Matches `livekit` / `livekit-agents` (`Apache-2.0`); enterprise-standard. | Minimal single-page friction. | Contributors cannot rely on clear terms. |
| **Third-party dependency obligations** | Does **not** override or resolve third-party licenses (`psycopg` `LGPL-3.0-only`, `livekit-local-inference` `MODEL_LICENSE`, etc.). | Same — third-party obligations remain separate. | Same. |
| **Maintenance implications** | Update ADR-000 to `Confirmed` & `README.md` badge to `Apache-2.0`; keep `LICENSE` as-is. | Replace `LICENSE` text, update ADR-000 and `README.md`. | Keep `Decision Pending` status; hold release. |

**Owner Decision:** `PENDING` (no explicit owner decision supplied in Step 2M).

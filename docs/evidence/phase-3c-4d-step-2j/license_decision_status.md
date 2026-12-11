# License Decision Status (B-04 & G-02)
## Phase 3C.4D Step 2J

**Status:** `PENDING PROJECT OWNER CONFIRMATION`

---

## 1. Current State (`VERIFIED`)

| Artifact | State | Modified in Step 2J? |
|----------|-------|----------------------|
| `LICENSE` | Contains Apache License 2.0 text | No (left untouched) |
| `docs/architecture/technology-decisions.md` (ADR-000) | `PROPOSED (Pending Project Owner Approval)` | No (left untouched) |
| `README.md` | Badge updated to `License-Decision Pending`; §7 states `PENDING PROJECT OWNER CONFIRMATION` and explains that `LICENSE` contains Apache 2.0 text while formal ADR-000 approval remains pending | Yes |

---

## 2. Apache 2.0 vs. MIT Summary

- **Apache 2.0:** Includes explicit contributor patent grant and patent retaliation clause; identical to `livekit` / `livekit-agents` / `livekit-plugins-*` dependencies; already present in `LICENSE`.
- **MIT:** Simpler, shorter, widely understood, but lacks explicit patent grant and patent retaliation provisions.
- **Separation from n8n:** Nexus communicates with n8n externally via HTTP/REST/webhooks and does not fork or modify n8n (which uses the Sustainable Use License).
- *(Informational only; not legal advice.)*

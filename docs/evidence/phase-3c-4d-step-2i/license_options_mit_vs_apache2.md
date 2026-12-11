# License Options: MIT vs Apache 2.0
## Phase 3C.4D Step 2I – Limited Open-Source Readiness Review

> [!CAUTION] This document is for informational purposes only and does not constitute legal advice. Consult a qualified attorney before making any licensing decision for publication or distribution.

---

## 1. Overview

The Nexus Agent Platform `LICENSE` file currently contains the **Apache 2.0** license text, while ADR-000 notes this is `PROPOSED (Pending Project Owner Approval)`. This document compares MIT and Apache 2.0 for reference when the project owner makes the final decision.

---

## 2. MIT License

### Characteristics
- Extremely brief (a single page)
- Requires attribution (copyright notice) in binary and source distributions
- Permits commercial use, modification, distribution, sublicensing
- **No explicit patent grant** — does not address patent rights at all
- **No patent retaliation clause**

### Practical implications for Nexus Agent Platform

| Factor | MIT |
|--------|-----|
| Enterprise adoption barrier | Low (familiar, brief, no patent provisions) |
| Patent risk to contributors | Unclear — no grant, no retaliation |
| Patent risk to users | No explicit grant from contributors |
| Compatibility with Apache 2.0 deps | ✅ Compatible (MIT is permissive) |
| Compatibility with livekit (Apache 2.0) | ✅ Compatible |
| OSS community perception | Widely trusted, minimal friction |
| Proprietary fork risk | Higher — no copyleft, no patent retaliation |

---

## 3. Apache 2.0 License

### Characteristics
- Longer, more explicit
- Requires attribution (NOTICE file propagation)
- Permits commercial use, modification, distribution, sublicensing
- **Explicit patent grant:** Contributors grant users a royalty-free, worldwide patent license for the contribution
- **Patent retaliation clause:** Any contributor who initiates patent litigation against the project loses their patent license
- **Additional requirements:** Preservation of NOTICE file, state-of-changes marking

### Practical implications for Nexus Agent Platform

| Factor | Apache 2.0 |
|--------|-----------|
| Enterprise adoption barrier | Low (well understood by legal teams) |
| Patent risk to contributors | Mitigated by explicit grant scope |
| Patent risk to users | Lower — explicit royalty-free patent grant |
| Compatibility with MIT deps | ✅ Compatible |
| Compatibility with livekit (Apache 2.0) | ✅ Identical license — no compatibility friction |
| OSS community perception | Trusted, enterprise-preferred |
| Proprietary fork risk | Slightly lower due to patent retaliation clause |

---

## 4. Key Differences Summary

| Dimension | MIT | Apache 2.0 |
|-----------|-----|-----------|
| Patent grant | ❌ None | ✅ Explicit |
| Patent retaliation | ❌ None | ✅ Yes |
| File complexity | Low (1 page) | Medium (3+ pages + NOTICE) |
| NOTICE file required | No | Yes (if applicable) |
| Enterprise legal review time | Faster (familiar) | Comparable (also familiar) |
| Compatibility with key deps | ✅ | ✅ |

---

## 5. Recommendation Guidance

For Nexus Agent Platform, the following factors favor **Apache 2.0**:

1. **Dependency alignment:** `livekit`, `livekit-agents`, and `livekit-plugins-*` are all Apache 2.0. Using the same license eliminates any license compatibility analysis for the most critical dependency.
2. **Patent clarity:** Voice and AI platform software often intersects with patents. Apache 2.0's explicit patent grant gives users more certainty.
3. **Existing license file:** The `LICENSE` file already contains Apache 2.0 text; changing it would require re-review.

No factors specifically favor MIT over Apache 2.0 for this codebase.

---

## 6. n8n and PostgreSQL Compatibility Note

- **n8n** uses the [Sustainable Use License](https://github.com/n8n-io/n8n/blob/master/LICENSE.md) (a source-available, not OSS license). Integration with n8n as a tool is unaffected by Nexus's own license choice.
- **PostgreSQL** (server) uses the [PostgreSQL License](https://www.postgresql.org/about/licence/) (a permissive BSD-style license). Compatible with Apache 2.0 and MIT.

---

## 7. Conclusion

The existing Apache 2.0 choice is well-suited for Nexus Agent Platform given its dependency on `livekit` (Apache 2.0) and the patent clarity it provides. The only required action before publication is resolving the ADR-000 status discrepancy (see `open_source_readiness_audit.md` B-04).

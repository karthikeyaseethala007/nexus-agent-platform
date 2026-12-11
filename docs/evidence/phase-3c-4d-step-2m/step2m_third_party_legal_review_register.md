# Step 2M Third-Party Legal Review Register
## Phase 3C.4D Step 2M

**Status:** **`LEGAL_REVIEW_REQUIRED`**  
**Disclaimer:** Observed `.dist-info` metadata and local license files only; not a legal opinion. No packages were removed or replaced.

---

## Docker vs. Source Distribution Context (`VERIFIED`)

All 9 packages below are **pinned in `poc/voice-agent/requirements.lock`** and installed into the container image built by `poc/voice-agent/docker/Dockerfile` (`pip install --require-hashes --no-deps -r /app/requirements.lock`).

---

## Legal-Review Checklist

| Package | Version | Metadata & Local License Files (`VERIFIED`) | In `requirements.lock` / Docker Image? | Unresolved Question for Qualified Legal Reviewer |
|---|---|---|---|---|
| `psycopg` | `3.3.9` | `LGPL-3.0-only` (`licenses/LICENSE.txt` present) | **Yes** | Obligations for declaring `psycopg[binary]` in source repo vs. distributing container images containing `psycopg`. |
| `psycopg-binary` | `3.3.9` | `LGPL-3.0-only` (`licenses/LICENSE.txt` present) | **Yes** | LGPL-3.0-only relinking/source-offer/notice obligations for bundled binary wheels in distributed Docker images. |
| `psycopg-pool` | `3.3.3` | `LGPL-3.0-only` (`licenses/LICENSE.txt` present) | **Yes** | Same LGPL-3.0-only container distribution review. |
| `crc32c` | `2.8` | `LGPL-2.1-or-later` (transitive via `oci`; 4 license/notice files present) | **Yes** | LGPL-2.1-or-later notice/relinking obligations in container distribution. |
| `certifi` | `2026.11.20` | `MPL-2.0` (transitive via `requests`/`httpx`/`livekit-agents`/`oci`; `LICENSE` present) | **Yes** | Confirm unmodified MPL-2.0 compliance in container redistribution. |
| `livekit-local-inference` | `0.3.2` | `Apache-2.0 AND LicenseRef-LiveKit-Model` (`LICENSE` = Apache 2.0; **`MODEL_LICENSE`** = *LiveKit Model License Agreement* restricting use solely to LiveKit Agents framework, no standalone use) | **Yes** | Review `MODEL_LICENSE` proprietary/framework-restriction terms for OSS compatibility and Docker image redistribution. |
| `colorama` | `0.4.6` | Metadata `NOASSERTION`; local `licenses/LICENSE.txt` = BSD-3-Clause | **Yes** | Confirm BSD-3-Clause notice compliance. |
| `markdown-it-py` | `4.3.0` | Metadata `NOASSERTION`; local `licenses/LICENSE` = MIT | **Yes** | Confirm MIT notice compliance. |
| `mdurl` | `0.1.2` | Metadata `NOASSERTION`; local `LICENSE` = MIT | **Yes** | Confirm MIT notice compliance. |

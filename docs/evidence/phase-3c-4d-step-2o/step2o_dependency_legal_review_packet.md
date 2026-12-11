# Step 2O Dependency Legal Review Packet
## Phase 3C.4D, Step 2O

**Required Result:** **`LEGAL_REVIEW_REQUIRED`**  
**Disclaimer:** Observed local metadata and license text only; not a legal conclusion. No dependencies were modified, removed, or replaced.

---

## 1. Distribution Context (`VERIFIED`)

- **Source repository:** Declares `psycopg[binary]>=3.1.0` in `pyproject.toml`, `requirements.txt`, and `poc/voice-agent/pyproject.toml`.
- **Docker container (`poc/voice-agent/docker/Dockerfile`):** Installs all pinned packages from `poc/voice-agent/requirements.lock` (`2,169` SHA-256 hashes) via `pip install --no-cache-dir --require-hashes --no-deps`. All 9 packages below are **required/pinned in `requirements.lock`** and included in built container images.

---

## 2. Package Review Packet

| Package | Version | License / Metadata (`VERIFIED`) | Direct / Indirect | Unresolved Legal Questions |
|---|---|---|---|---|
| `psycopg`, `psycopg-binary`, `psycopg-pool` | `3.3.9`, `3.3.9`, `3.3.3` | `LGPL-3.0-only` (`licenses/LICENSE.txt`) | `psycopg` direct; `-binary` & `-pool` transitive/extra | LGPL-3.0-only notice, relinking, and source-offer obligations if container images are distributed to third parties. |
| `crc32c` | `2.8` | `LGPL-2.1-or-later` (4 license/notice files) | Indirect (via `oci`) | LGPL-2.1-or-later obligations in distributed container images. |
| `certifi` | `2026.11.20` | `MPL-2.0` (`LICENSE`) | Indirect (via `requests`/`httpx`/`livekit-agents`/`oci`) | Unmodified MPL-2.0 compliance in container redistribution. |
| `livekit-local-inference` | `0.3.2` | `Apache-2.0` (`LICENSE`) + **`MODEL_LICENSE`** (*LiveKit Model License Agreement*: proprietary LiveKit models usable freely **only** with the LiveKit Agents framework; **prohibits standalone use or use with any other frameworks**) | Indirect (required by `livekit-agents<0.4,>=0.3.0`) | Compatibility of framework-restricted `MODEL_LICENSE` with open-source repository / Docker image distribution to third parties. |
| `colorama`, `markdown-it-py`, `mdurl` | `0.4.6`, `4.3.0`, `0.1.2` | `NOASSERTION` metadata; local files show BSD-3-Clause (`colorama`) and MIT (`markdown-it-py`, `mdurl`) | Indirect (via `livekit-agents`/`rich`) | Confirm upstream notice compliance despite missing `License-Expression` metadata. |

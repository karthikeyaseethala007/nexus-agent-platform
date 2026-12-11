# Step 2P Qualified Legal Review Packet
## Phase 3C.4D, Step 2P

**Status:** **`LEGAL_REVIEW_REQUIRED`**  
**Disclaimer:** Observed metadata and local license texts only; not a legal conclusion. No dependencies, lockfiles, or Docker configuration were modified.

---

## 1. Distribution Model (`VERIFIED`)

- **Source repository:** Declares `psycopg[binary]>=3.1.0` in `pyproject.toml`, `requirements.txt`, `poc/voice-agent/pyproject.toml`.
- **Docker container (`poc/voice-agent/docker/Dockerfile`):** Installs all pinned packages from `poc/voice-agent/requirements.lock` (`2,169` SHA-256 digests) via `pip install --no-cache-dir --require-hashes --no-deps`. All 9 packages below are **included in the Docker image**.

---

## 2. Dependencies for Qualified Counsel

| Package | Version | Metadata & Local License Reference (`VERIFIED` in `.venv`) | Relationship | Questions Requiring Legal Interpretation |
|---|---|---|---|---|
| `psycopg` | `3.3.9` | `LGPL-3.0-only` (`psycopg-3.3.9.dist-info/licenses/LICENSE.txt`) | Direct | LGPL-3.0-only obligations for source declarations vs. Docker container distribution. |
| `psycopg-binary` | `3.3.9` | `LGPL-3.0-only` (`psycopg_binary-3.3.9.dist-info/licenses/LICENSE.txt`) | Transitive (`psycopg[binary]`) | LGPL-3.0-only relinking/source-offer/notice obligations for bundled binary wheels in distributed containers. |
| `psycopg-pool` | `3.3.3` | `LGPL-3.0-only` (`psycopg_pool-3.3.3.dist-info/licenses/LICENSE.txt`) | Transitive (`psycopg` pool extra) | Same LGPL-3.0-only container distribution check. |
| `crc32c` | `2.8` | `LGPL-2.1-or-later` (`crc32c-2.8.dist-info/licenses/LICENSE*`) | Transitive (`oci`) | LGPL-2.1-or-later obligations in distributed containers. |
| `certifi` | `2026.11.20` | `MPL-2.0` (`certifi-2026.11.20.dist-info/licenses/LICENSE`) | Transitive (`requests`/`httpx`/`livekit-agents`/`oci`) | Unmodified MPL-2.0 compliance in container redistribution. |
| `livekit-local-inference` | `0.3.2` | `Apache-2.0` (`LICENSE`) + **`MODEL_LICENSE`** (*LiveKit Model License Agreement*: proprietary LiveKit models usable freely **only** with the LiveKit Agents framework; **prohibits standalone use or use with other frameworks**) | Transitive (`livekit-agents`) | Compatibility of framework-restricted `MODEL_LICENSE` with open-source repository and Docker image redistribution. |
| `colorama` | `0.4.6` | Metadata `NOASSERTION`; local `licenses/LICENSE.txt` = BSD-3-Clause | Transitive | Confirm BSD-3-Clause notice compliance despite missing metadata field. |
| `markdown-it-py` | `4.3.0` | Metadata `NOASSERTION`; local `licenses/LICENSE` = MIT | Transitive | Confirm MIT notice compliance despite missing metadata field. |
| `mdurl` | `0.1.2` | Metadata `NOASSERTION`; local `LICENSE` = MIT | Transitive | Confirm MIT notice compliance despite missing metadata field. |

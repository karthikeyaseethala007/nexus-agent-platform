# Step 2N Dependency Legal Review Status
## Phase 3C.4D Step 2N

**Gate Status:** **`LEGAL_REVIEW_REQUIRED` (External Legal Review Pending)**  
**Disclaimer:** Metadata & local license text summary only; not a legal conclusion. No dependencies were modified, removed, or replaced.

---

## 1. Newly Verified Facts

- `poc/voice-agent/.venv/bin/python -m pip check` → `No broken requirements found.`
- `poc/voice-agent/docker/Dockerfile` lines 33–34 install `poc/voice-agent/requirements.lock` via `pip install --no-cache-dir --require-hashes --no-deps -r /app/requirements.lock`.

## 2. Carried-Forward Verified Metadata (Step 2L / Step 2M)

All 9 packages below are pinned in `requirements.lock` (thus included in Docker image builds):

| Package | Version | Observed Metadata / Local License File | External Legal Review Requirement |
|---|---|---|---|
| `psycopg`, `psycopg-binary`, `psycopg-pool` | `3.3.9`, `3.3.9`, `3.3.3` | `LGPL-3.0-only` (`LICENSE.txt` present) | Source declaration vs. Docker binary wheel redistribution obligations. |
| `crc32c` | `2.8` | `LGPL-2.1-or-later` (transitive via `oci`) | Container redistribution obligations. |
| `certifi` | `2026.11.20` | `MPL-2.0` (transitive) | Unmodified file-level copyleft compliance in container builds. |
| `livekit-local-inference` | `0.3.2` | `Apache-2.0` (`LICENSE`) + **`MODEL_LICENSE`** (*LiveKit Model License Agreement*: restricts use solely to LiveKit Agents framework; **prohibits standalone use or use with other frameworks**) | Compatibility of proprietary/framework-restricted `MODEL_LICENSE` with open-source distribution and Docker image packaging. |
| `colorama`, `markdown-it-py`, `mdurl` | `0.4.6`, `4.3.0`, `0.1.2` | `NOASSERTION` metadata; local files show BSD-3-Clause (`colorama`) and MIT (`markdown-it-py`, `mdurl`) | Confirm upstream license notice compliance. |

## 3. License Position (Unchanged)

- `LICENSE` contains Apache-2.0 text; ADR-000 remains `PROPOSED`; `README.md` remains `Decision Pending`.

# Step 2L Third-Party Legal Review Record
## Phase 3C.4D Step 2L

**Gate Status:** `LEGAL_REVIEW_REQUIRED`  
**Disclaimer:** Observed facts and metadata only; not a legal opinion. No packages were removed, replaced, or modified.

---

## 1. Distribution Analysis (`VERIFIED` from repository files)

- **Root & PoC Python packaging (`pyproject.toml`, `requirements.txt`, `poc/voice-agent/pyproject.toml`):** Declares dependencies only; does not bundle third-party wheels in Git.
- **Container build (`poc/voice-agent/docker/Dockerfile`):** Installs pinned dependencies from `poc/voice-agent/requirements.lock` into a Python 3.12 container image (`pip install --require-hashes --no-deps -r /app/requirements.lock`).
- **Pre-built binary in working tree:** `poc/voice-agent/bin/livekit-server` (untracked binary) is excluded from the proposed release allowlist and `.gitignore`.

---

## 2. Packages Requiring Qualified Legal Review

| Package | Observed Metadata | Distribution Scenario | Legal Question |
|---------|-------------------|-----------------------|----------------|
| `psycopg`, `psycopg-binary`, `psycopg-pool` | `LGPL-3.0-only` | Source repo declaration (`psycopg[binary]>=3.1.0`) vs. distributed Docker container (`Dockerfile`) | What LGPL-3.0-only notice, source-offer, or relinking obligations apply if container images containing `psycopg`/`psycopg-binary` are distributed? *(Technical alternatives if advised by counsel, options only: `asyncpg` `Apache-2.0` or `pg8000` `BSD-3-Clause`.)* |
| `crc32c==2.8` | `LGPL-2.1-or-later` (transitive via `oci`) | Container image (`Dockerfile` / `requirements.lock`) | Same LGPL-2.1-or-later container distribution check. |
| `certifi==2026.11.20` | `MPL-2.0` (transitive via `httpx`/`requests`/`livekit-agents`) | Container image | Confirm unmodified MPL-2.0 redistribution compliance. |
| `livekit-local-inference==0.3.2` | `Apache-2.0 AND LicenseRef-LiveKit-Model` | Container image / runtime install | Review `LicenseRef-LiveKit-Model` terms for commercial/OSS compatibility. |
| `colorama`, `markdown-it-py`, `mdurl` | `NOASSERTION` | Transitive runtime/dev | Confirm upstream license files (typically MIT/BSD, requires manual verification). |

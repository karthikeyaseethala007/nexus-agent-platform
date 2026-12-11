# Step 2K Third-Party Licensing Review
## Phase 3C.4D Step 2K

**Gate Status:** `LEGAL_REVIEW_REQUIRED`  
**Disclaimer:** This review summarizes observed package metadata only and does not constitute a legal opinion.

---

## 1. `psycopg` & `psycopg-binary` Investigation (`VERIFIED` from metadata)

| Question | Observed Fact |
|----------|---------------|
| Declared variants | `pyproject.toml` and `requirements.txt` declare `psycopg[binary]>=3.1.0`; `poc/voice-agent/pyproject.toml` declares `psycopg[binary]>=3.1.0`; `poc/voice-agent/requirements.lock` pins `psycopg==3.3.9`. |
| Installed variants | `psycopg==3.3.9`, `psycopg-binary==3.3.9`, `psycopg-pool==3.3.3` are all installed in `poc/voice-agent/.venv`. |
| Declared license | All three report `LGPL-3.0-only` in `.dist-info` metadata. |
| Current distribution | Source-only Git repository; no wheel, binary installer, or public container image is currently published. `poc/voice-agent/docker/Dockerfile` builds a container image installing `requirements.lock`. |
| Definitive conclusion | **Not possible offline** — requires qualified legal review. |

### Distribution Scenarios & Legal Questions
1. **Source-only repository release:** Does declaring `psycopg[binary]>=3.1.0` in `pyproject.toml`/`requirements.txt` without bundling binaries trigger any `LGPL-3.0-only` notice requirements?
2. **Container image distribution (`Dockerfile`):** If pre-built Docker images containing `psycopg` / `psycopg-binary` are distributed, what LGPL-3.0-only relinking/source-offer/notice obligations apply?
3. **Technical alternatives (options only, not implemented):** `asyncpg` (`Apache-2.0`, already present in `.venv` at `0.32.0`) or `pg8000` (`BSD-3-Clause`), if legal counsel advises avoiding LGPL-3.0-only in distributed images.

---

## 2. Other SBOM Packages Flagged for Manual Review (`VERIFIED`)

| Package | Version | Declared Metadata | Review Note |
|---------|---------|-------------------|-------------|
| `crc32c` | `2.8` | `LGPL-2.1-or-later` | Weak copyleft; check transitive consumer and container redistribution obligations. |
| `certifi` | `2026.11.20` | `MPL-2.0` | Weak file-level copyleft; usually benign if unmodified, confirm with counsel. |
| `livekit-plugins-silero` (or model dep) | `1.8.13` | `Apache-2.0 AND LicenseRef-LiveKit-Model` | Custom `LicenseRef-LiveKit-Model` term requires inspection. |
| `colorama`, `markdown-it-py`, `mdurl` | `0.4.6`, `4.3.0`, `0.1.2` | `NOASSERTION` | Missing/unparsed license field in `.dist-info`; verify upstream license manually. |

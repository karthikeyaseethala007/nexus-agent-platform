# Step 2L Dependency License Metadata Verification
## Phase 3C.4D Step 2L

**Inspection scope:** Direct & transitive `.dist-info` metadata in `poc/voice-agent/.venv`, cross-checked against Step 2K SBOMs (`sbom_cyclonedx.json`, `sbom_spdx.json`).  
**Limitation:** Reflects the currently installed `poc/voice-agent/.venv` environment, not a clean PyPI resolution.

---

## Verified Package Metadata & Dependency Paths (`VERIFIED`)

| Package | Version | Declared License Metadata | Direct / Transitive Path | Metadata Limitation |
|---------|---------|--------------------------|--------------------------|---------------------|
| `psycopg` | `3.3.9` | `LGPL-3.0-only` | **Direct** (`pyproject.toml`, `requirements.txt`, `poc/voice-agent/pyproject.toml` via `psycopg[binary]>=3.1.0`; `requirements.lock` pins `psycopg==3.3.9`) | `License-Expression` metadata verified; full license text in `.dist-info/licenses/` not audited line-by-line. |
| `psycopg-binary` | `3.3.9` | `LGPL-3.0-only` | **Transitive** via `psycopg[binary]` (`psycopg-binary==3.3.9`) | Binary wheel present in `.venv`. |
| `psycopg-pool` | `3.3.3` | `LGPL-3.0-only` | **Optional/Transitive** (`psycopg` extra `pool`, installed in `.venv`) | Not directly declared in root `pyproject.toml`. |
| `crc32c` | `2.8` | `LGPL-2.1-or-later` | **Transitive** via `oci` (`oci -> crc32c==2.8.0`) | `oci` is in `requirements.lock` / `.venv` (not directly in root `pyproject.toml`). |
| `certifi` | `2026.11.20` | `MPL-2.0` | **Transitive** via `requests`, `httpx`, `httpcore`, `livekit-agents`, `oci` | `MPL-2.0` metadata verified. |
| `livekit-local-inference` | `0.3.2` | `Apache-2.0 AND LicenseRef-LiveKit-Model` | **Transitive** via `livekit-agents` (`livekit-local-inference<0.4,>=0.3.0`) | Custom `LicenseRef-LiveKit-Model` requires inspecting package `LICENSE` / model terms. |
| `colorama` | `0.4.6` | `NOASSERTION` | **Transitive** via `livekit-agents`, `typer` (`pygments`/`pytest`/`psutil` Windows extras) | Missing/unparsed license field in `.dist-info`. |
| `markdown-it-py` | `4.3.0` | `NOASSERTION` | **Transitive** via `rich` | Missing/unparsed license field in `.dist-info`. |
| `mdurl` | `0.1.2` | `NOASSERTION` | **Transitive** via `markdown-it-py` | Missing/unparsed license field in `.dist-info`. |

# Step 2K Dependency SBOM Report
## Phase 3C.4D Step 2K

**SBOM Artifacts Generated:**
- [`sbom_cyclonedx.json`](sbom_cyclonedx.json) (CycloneDX 1.5 JSON)
- [`sbom_spdx.json`](sbom_spdx.json) (SPDX 2.3 JSON)

**SBOM Completeness Classification:** **Complete only for the current installed environment (`poc/voice-agent/.venv`)** — NOT a clean PyPI resolution.

---

## 1. Methodology (`VERIFIED`)

- `cyclonedx-py` and `syft` are not installed locally, and PyPI network access is prohibited.
- Generated CycloneDX 1.5 and SPDX 2.3 JSON documents offline using Python `importlib.metadata` over `poc/voice-agent/.venv`, cross-referenced with `pyproject.toml` and `poc/voice-agent/pyproject.toml`.
- **Total installed packages inventoried:** 104
- **Total dependency relationships recorded:** 230
- No package versions or license identifiers were invented; missing license metadata is recorded as `NOASSERTION` (SPDX) or empty `licenses` (CycloneDX).

---

## 2. Limitations

- Reflects the local macOS `poc/voice-agent/.venv` (Python 3.14) installed environment rather than a fresh Linux `amd64`/`arm64` resolution of `pyproject.toml` or `poc/voice-agent/requirements.lock`.
- `pip-audit` is not installed; vulnerability CVE scanning was not performed (`NOT VERIFIED`).

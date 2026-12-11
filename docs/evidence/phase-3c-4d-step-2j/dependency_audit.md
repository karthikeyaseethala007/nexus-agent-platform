# Dependency Audit (B-03)
## Phase 3C.4D Step 2J

**Files modified:** `pyproject.toml`, `requirements.txt`, `poc/voice-agent/pyproject.toml`  
**Status:** `VERIFIED` (metadata & installed `.venv` consistency checked offline; fresh PyPI network install `NOT TESTED` due to offline boundary)

---

## 1. Production Imports Located

- `httpx` imported in:
  - `poc/voice-agent/src/core/auth.py`
  - `poc/voice-agent/src/core/model_adapters.py`
  - `poc/voice-agent/src/web/server.py`
  - `poc/voice-agent/src/telephony/carrier_edge.py`
  - `poc/voice-agent/src/voice_engine/openrouter_accounting.py`
  - `poc/voice-agent/src/voice_engine/voice_model_qualification.py`
- `psutil` imported in:
  - `poc/voice-agent/src/voice_engine/voice_model_qualification.py`
  - `poc/voice-agent/src/voice_engine/metrics_exporter.py`
  - `poc/voice-agent/src/voice_engine/livekit_worker_integration.py`
- `fastapi` imported in `poc/voice-agent/src/web/server.py`.

---

## 2. Version Constraints Added

Aligned with `poc/voice-agent/requirements.lock` (`httpx==0.28.1`, `psutil==7.2.2`) and `.venv` (`fastapi==0.165.0`, `PyYAML==6.0.4`):
- `httpx>=0.28.0,<1.0.0`
- `psutil>=7.0.0,<8.0.0`
- `fastapi>=0.115.0`
- `PyYAML>=6.0.0` (under `[project.optional-dependencies].dev` in `pyproject.toml` and dev section in `requirements.txt`)

---

## 3. Validation

- `poc/voice-agent/.venv/bin/python -m pip check` → `No broken requirements found.` (`VERIFIED`)
- `test_oss_dependencies_declare_httpx_and_psutil` → `PASSED` (`VERIFIED`)
- Clean network installation from PyPI → `NOT TESTED` (no external network access permitted in this phase).

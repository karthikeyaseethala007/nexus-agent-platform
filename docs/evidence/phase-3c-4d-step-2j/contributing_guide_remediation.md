# Contributing Guide Remediation (B-02)
## Phase 3C.4D Step 2J

**File modified:** `CONTRIBUTING.md`  
**Status:** `VERIFIED`

---

## Changes Made

1. Replaced the fictional directory table (`infrastructure/`, `services/`, `agents/`, `workflows/`, `integrations/`, `database/`) with the actual repository structure:
   - `poc/voice-agent/` (active PoC & Phase 3B/3C runtime, `docker/`, `benchmarks/`, `requirements.lock`)
   - `infra/terraform/` (declarative IaC templates — not applied locally)
   - `docs/` (`architecture/`, `ecosystem/`, `evidence/`)
   - `tests/` and `poc/voice-agent/tests/`
   - Root config files (`pyproject.toml`, `requirements.txt`, `pytest.ini`, `.env.example`, `LICENSE`, `SECURITY.md`, `CHANGELOG.md`, `README.md`)
2. Explicitly marked `services/`, `agents/`, `workflows/`, `integrations/`, `database/`, `infrastructure/` as planned target-architecture directories not yet materialized at root.
3. Added accurate Python 3.11+ dependency installation and offline `pytest` commands.
4. Documented `.env.example` / `.env` secret handling and stated that live provider testing requires separate explicit authorization (`allow_live_execution=False` by default).

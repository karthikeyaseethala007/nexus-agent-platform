# Python 3.12 Compatibility Verification Plan

**Current Status:** **`BLOCKED (Authorization)`** (`A1=NO` — Python 3.12 dependency compatibility is `UNVERIFIED`).
**Constraint:** Do not create a Python 3.12 virtualenv or download/install packages without explicit `A1=YES` authorization.

---

## 1. Exact Dependency List (`requirements.txt` & `poc/voice-agent/pyproject.toml`)

### Exact Pins
- `mem0ai==2.2.1`
- `feedparser==6.0.14`
- `yt-dlp==2026.8.19`

### Bounded Runtime Dependencies
- `oci>=2.193.0,<3.0.0`
- `psycopg-pool>=3.2.0,<4.0.0`
- `redis>=8.2.0,<9.0.0`
- `uvicorn>=0.30.0,<1.0.0`
- `httpx>=0.28.0,<1.0.0`
- `psutil>=7.0.0,<8.0.0`
- `numpy>=2.0.0,<3.0.0`
- `livekit-agents>=1.8.13,<2.0.0`
- `livekit-api>=1.2.3,<2.0.0`
- `livekit-plugins-silero>=1.8.13,<2.0.0`
- `livekit-plugins-deepgram>=1.8.13,<2.0.0`
- `livekit-plugins-cartesia>=1.8.13,<2.0.0`
- `livekit-plugins-elevenlabs>=1.8.13,<2.0.0`

### Lower-Bounded Runtime Dependencies
- `cryptography>=42.0.0`, `PyJWT>=2.8.0`
- `psycopg[binary]>=3.1.0`
- `fastapi>=0.115.0`, `pydantic>=2.0.0`, `aiohttp>=3.9.0`, `requests>=2.31.0`, `websockets>=12.0`
- `livekit>=1.2.1`, `onnxruntime>=1.20.0` (`pyproject.toml`), `PyYAML>=6.0.0`

### Test / Dev Dependencies
- `pytest>=8.0.0`, `pytest-asyncio>=0.23.0`, `anyio>=4.0.0`, `respx>=0.22.0,<1.0.0` (`pyproject.toml` `[project.optional-dependencies].dev`)

---

## 2. Exact Verification Procedure (Run Only After `A1=YES`)

```bash
# 1. Verify python3.12 availability
python3.12 --version

# 2. Create temporary isolated venv outside .venv and repo
python3.12 -m venv /tmp/nexus-py312-verify
source /tmp/nexus-py312-verify/bin/activate

# 3. Fresh install from repository manifests
pip install --upgrade pip
pip install -r /Users/karthikeya.s/Documents/agent/requirements.txt
pip install -e "/Users/karthikeya.s/Documents/agent/poc/voice-agent[dev]" --no-deps

# 4. Run offline baseline (no DB connections, no live SFU, excluding Harness 2)
cd /Users/karthikeya.s/Documents/agent/poc/voice-agent
pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py --ignore=tests/test_harness2.py -q --tb=short

# 5. Run Postgres guard & external acceptance offline checks
pytest tests/test_postgres_isolation_guard.py tests/test_stage3k_external_acceptance.py -v

# 6. Clean up temporary venv afterwards
deactivate
rm -rf /tmp/nexus-py312-verify
```

**Success Criteria:** Zero dependency resolution conflicts, zero import/ABI failures on Python 3.12, and offline test counts match the verified baseline (`237 passed, 7 skipped` Nexus platform-only offline baseline + `24 passed` in the separate `test_postgres_isolation_guard.py` + `test_stage3k_external_acceptance.py` suite) with zero skipped/weakened assertions.

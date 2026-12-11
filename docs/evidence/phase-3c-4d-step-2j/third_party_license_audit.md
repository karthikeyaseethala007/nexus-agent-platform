# Third-Party License Audit (§12)
## Phase 3C.4D Step 2J

**Source of license information:** `importlib.metadata` inspection of installed distributions in `poc/voice-agent/.venv` (`VERIFIED`).  
**Scope note:** Covers direct runtime and dev dependencies only. Transitive dependencies are NOT cleared by this inspection alone and require full SBOM / legal review prior to public distribution.

---

## 1. Direct Runtime & Dev Dependencies

| Package | Version Constraint | Installed Version | Declared License (`VERIFIED`) | Attribution / Legal Review Notes |
|---------|-------------------|-------------------|-------------------------------|----------------------------------|
| `cryptography` | `>=42.0.0` | `50.0.2` | `Apache-2.0 OR BSD-3-Clause` | Permissive; preserve copyright/notice in binary bundles. |
| `fastapi` | `>=0.115.0` | `0.165.0` | `MIT` | Permissive. |
| `httpx` | `>=0.28.0,<1.0.0` | `0.28.1` | `BSD-3-Clause` | Permissive. |
| `psutil` | `>=7.0.0,<8.0.0` | `7.2.2` | `BSD-3-Clause` | Permissive. |
| `psycopg` / `psycopg-binary` | `>=3.1.0` | `3.3.9` | **`LGPL-3.0-only`** | **MANUAL LEGAL REVIEW REQUIRED** (copyleft/weak-copyleft library; dynamic-linking & notice obligations for container/binary redistribution). |
| `pydantic` | `>=2.0.0` | `2.14.4` | `MIT` | Permissive. |
| `aiohttp` | `>=3.9.0` | `3.14.5` | `Apache-2.0 AND MIT` | Permissive. |
| `requests` | `>=2.31.0` | `2.34.2` | `Apache-2.0` | Permissive. |
| `PyJWT` | `>=2.8.0` | `2.15.1` | `MIT` | Permissive. |
| `websockets` | `>=12.0` | `17.4` | `BSD-3-Clause` | Permissive. |
| `livekit` | `>=1.2.1` | `1.2.1` | `Apache-2.0` | Permissive; NOTICE preservation if bundled. |
| `livekit-agents` | `>=1.8.13` | `1.8.13` | `Apache-2.0` | Permissive. |
| `livekit-api` | `>=1.2.3` | `1.2.3` | `Apache-2.0` | Permissive. |
| `livekit-plugins-silero` | `>=1.8.13` | `1.8.13` | `Apache-2.0` | Permissive (bundled Silero VAD model weights: check upstream Silero MIT/model terms in container builds). |
| `livekit-plugins-deepgram` | `>=1.8.13` | `1.8.13` | `Apache-2.0` | Permissive. |
| `livekit-plugins-cartesia` | `>=1.8.13` | `1.8.13` | `Apache-2.0` | Permissive. |
| `livekit-plugins-elevenlabs` | `>=1.8.13` | `1.8.13` | `Apache-2.0` | Permissive. |
| `onnxruntime` | `>=1.20.0` | `1.32.0` | `MIT License` | Permissive. |
| `pytest` (dev) | `>=8.0.0` | `9.2.0` | `MIT` | Dev/test only. |
| `pytest-asyncio` (dev) | `>=0.23.0` | `1.5.0` | `Apache-2.0` | Dev/test only. |
| `anyio` (dev) | `>=4.0.0` | `4.16.0` | `MIT` | Dev/test only. |
| `PyYAML` (dev) | `>=6.0.0` | `6.0.4` | `MIT` | Dev/test only. |

---

## 2. External Service / Integration Note

- **n8n Community Edition:** Not a Python package dependency; external service governed by n8n's Sustainable Use License (fair-code). Nexus communicates over HTTP/webhooks only.
- **PostgreSQL 16 Server:** External database server governed by the PostgreSQL License (permissive). Distinct from the Python `psycopg` (`LGPL-3.0-only`) client driver.
- **Root `NOTICE` file:** Not currently present in the repository; recommended if Apache 2.0 is confirmed and third-party notices are consolidated.

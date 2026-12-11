# Test and Regression Report (§15)
## Phase 3C.4D Step 2J

**Python environment:** `poc/voice-agent/.venv/bin/python` (offline, `allow_live_execution=False`)

---

## 1. Test Execution Results (`VERIFIED`)

### Batch 1 (`pytest` process 1 — isolated `sys.modules` in Step 2I test file)

| Suite | Passed | Failed | Notes |
|-------|--------|--------|-------|
| `tests/test_phase3c4d_step2i_budget_enforcement.py` | 34 | 0 | Baseline 34/34 maintained |
| `tests/test_phase3c4c_openrouter_reasoning_accounting.py` | 20 | 0 | Baseline 20/20 maintained |
| `tests/test_phase3c4d_step2j_oss_and_cartesia_remediation.py` | 8 | 0 | New Step 2J OSS & Cartesia tests |
| `tests/test_p05_deployment_security_static.py` | 4 | 0 | Dockerfile, Compose, Caddy, PgBouncer, IaC |
| **Batch 1 Total** | **66** | **0** | **PASS (0.30s)** |

### Batch 2 (`pytest` process 2 — standard package imports)

| Suite | Passed | Failed | Notes |
|-------|--------|--------|-------|
| `tests/test_phase3c4b_step1_guardrails.py` | — | 0 | Included in 60/60 |
| `tests/test_phase3c4d_step2a_streaming_worker.py` | — | 0 | Included in 60/60 |
| `tests/test_phase3c4d_step2b_readiness.py` | — | 0 | Included in 60/60 |
| `tests/test_phase3c4d_step2e_live_worker_guardrails.py` | — | 0 | Included in 60/60 |
| **Batch 2 Total** | **60** | **0** | **PASS (1.26s)** |

*(Note: Batch 1 and Batch 2 are run in separate `pytest` invocations because `test_phase3c4d_step2i_budget_enforcement.py` installs a stub `src.voice_engine` in `sys.modules` during collection.)*

---

## 2. Static, Dependency, and `.gitignore` Checks (`VERIFIED` / `NOT TESTED`)

- `py_compile` on `qualification_guardrails.py` and `test_phase3c4d_step2j_oss_and_cartesia_remediation.py`: **PASS**
- `poc/voice-agent/.venv/bin/python -m pip check`: **PASS** (`No broken requirements found.`)
- `git check-ignore -v test.db test.sqlite test.sqlite3 schema.sql`: **PASS** (`.db`/`.sqlite`/`.sqlite3` ignored; `.sql` trackable)
- Clean PyPI network install: **NOT TESTED** (no external network access permitted).

# Harness 2 — Operations Guide

## CLI Usage (from `poc/voice-agent`)

```bash
# 1. Discover and prioritize tasks (reuses Harness 1 manifest & acceptance readiness, zero network calls)
.venv/bin/python -m src.harness2 plan
.venv/bin/python -m src.harness2 next --json

# 2. Diagnose a failure log or stack trace
.venv/bin/python -m src.harness2 diagnose --text "ModuleNotFoundError: No module named 'oci'"

# 3. Validate a command against Nexus safety boundaries
.venv/bin/python -m src.harness2 safety-check --command "git push origin main"

# 4. Inspect persisted engineering memory summary
.venv/bin/python -m src.harness2 memory --json
```

## Mandatory Operational Rules
- Never run `git push`, `gh repo create`, `terraform apply/destroy`, or `--allow-paid-provider-calls` without explicit user authorization.
- Never store plaintext secrets, DSNs, or API keys in `.harness2_memory.json` or `.harness2_policy.json`.
- Always run targeted tests (`pytest tests/test_harness2.py`) before running the full offline baseline (`pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py`).

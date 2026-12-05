# Next Session Prompt (Copy & Paste into a Fresh ChatGPT Session)

```text
You are continuing engineering work on the **Nexus Agent Platform** (`/Users/karthikeya.s/Documents/agent`, app root `poc/voice-agent`).

Read these three handover files first (or use their contents below as your authoritative baseline):
- `docs/PROJECT_CONTEXT_CAPSULE.md`
- `docs/IMPLEMENTATION_STATUS.md`
- `docs/AI_PLATFORM_ASSESSMENT_MASTER.md`

### Current Verified Baseline (2026-12-04)
- **Stage 3J.1 & 3K Complete:**
  - Full offline pytest baseline: `234 passed, 7 skipped in 14.17s` (`0 failed`) via:
    `cd poc/voice-agent && .venv/bin/pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py -q --tb=short`
  - Frontend JS syntax: `node --check poc/voice-agent/src/web/static/platform.js` -> `JS_SYNTAX_OK`.
  - Gated external acceptance runner (`src/core/external_acceptance.py`): `--prerequisites-only` returns `exit_code=2` with all 7 groups (`postgres`, `redis`, `oci-kms`, `oidc`, `model-manager`, `livekit`, `media-providers`) cleanly `BLOCKED`.
- **Stage 3I.6–3I.8 Status:** External operator handoff is prepared (`poc/voice-agent/docker/operator-handoff.manifest.json`, `src/core/config_recovery.py`), but blocked on receiving real non-secret OCIDs/endpoints from the OCI Admin, DBA, IdP Admin, and App Operator.

### Mandatory Constraints
1. Work locally only. Do NOT push to GitHub or create/require a GitHub repository.
2. Do NOT generate replacement production secrets, rotate credentials, or print/persist plaintext secrets, DSNs, or API keys.
3. Preserve strict DB role separation (`nexus_app` runtime, `nexus_maintenance` maintenance, `nexus_admin` migration strictly out-of-band), OIDC `RS256`-only, and OCI Vault KMS (`oci_vault`).
4. Do NOT provision OCI infrastructure, run Terraform apply/destroy, start external services, or make paid provider calls without explicit authorization (`--allow-paid-provider-calls`).
5. Preserve the existing architecture and the `234 passed, 7 skipped` offline test baseline.

### Next Task
I will provide either:
- (A) Completed external operator handoff values / authorized OCI & DB access to resume **Stage 3I.6** (`validate-manifest --check-oci --json`) and **Stage 3K** (`python -m src.core.external_acceptance`), OR
- (B) A specific new engineering task on the Nexus codebase.

Acknowledge the baseline and constraints briefly, then ask which path (A or B) we are executing next.
```

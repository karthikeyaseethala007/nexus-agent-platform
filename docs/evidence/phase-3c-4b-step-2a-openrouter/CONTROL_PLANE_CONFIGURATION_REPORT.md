# Control-Plane Configuration Report: `openai/gpt-6.2-astra-pro`

**Date:** `2026-11-28`  
**Control-Plane State:** Runtime PostgreSQL `control_model_configs` **INTENTIONALLY LEFT UNSET** (`0` rows); validation tested offline against mock repository fixture.

---

## 1. Inspection & Policy Compliance (§5)

1. Inspected `PostgresModelRepository.upsert_model_config` and `list_model_configs` ([model_persistence.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_persistence.py)), `resolve_authorized_agent_config` ([agent_config.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/agent_config.py)), and schema migrations ([schema_migrations.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/schema_migrations.py)).
2. `control_model_configs` schema supports `(tenant_id, model_id, credential_mode, fallback_models, enabled, updated_at)` under PostgreSQL RLS (`FORCE ROW LEVEL SECURITY`).
3. Per §5 (*"Configure the exact model ID only if its catalogue and pricing validations pass"*):
   - Unmodified protected `OpenRouterAdapter` drops `completion_tokens_details.reasoning_tokens` and lacks `<=272k` input/reasoning bounds (`UNBOUNDED_REASONING_COST`).
   - `openai/gpt-6.2-astra-pro` is `is_voice_certified=False` (fails `require_voice_certified=True`).
   - `CENTRAL` `OPENROUTER_API_KEY` / `__nexus_central__` is unprovisioned (`CREDENTIAL_SOURCE_UNCONFIGURED`).
   - Therefore, local/production `control_model_configs` rows were **not seeded**; instead, fail-closed checks (`validate_openrouter_model_config`) were verified offline with `credential_mode="CENTRAL"`, `ExecutionMode.LIVE_ONLY`, and `is_voice_certified=False` enforcement.

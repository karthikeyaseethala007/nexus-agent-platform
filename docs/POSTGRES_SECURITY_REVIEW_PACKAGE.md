# PostgreSQL Destructive-Test Security Review Package

**Review Status:** **`PASS (Offline; Independent Review Required)`** — **NOT independently approved.**
**Constraint:** Do not connect to any database or set `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1` until independent review is complete and an isolated scratch database is provisioned.

---

## 1. Scope of Review

1. **Core Guard Implementation:** [db_config.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/db_config.py) (`L290–L446`)
2. **Acceptance Harness Runner:** [external_acceptance.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/external_acceptance.py) (`L103–L161`, `L289–L310`)
3. **All Six PostgreSQL Test Files:**
   - [test_phase2c_postgres.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_phase2c_postgres.py)
   - [test_phase2d_persistence_stress.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_phase2d_persistence_stress.py)
   - [test_stage3f3_postgres.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_stage3f3_postgres.py)
   - [test_stage3h3_postgres.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_stage3h3_postgres.py)
   - [test_stage3h4_postgres.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_stage3h4_postgres.py)
   - [test_stage3h5_postgres.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_stage3h5_postgres.py)
4. **Offline Guard Verification Suite:** [test_postgres_isolation_guard.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_postgres_isolation_guard.py) (`11` tests) + [test_stage3k_external_acceptance.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_stage3k_external_acceptance.py) (`13` tests) → `24 passed in 0.14s`.
5. **Complete Current Diff for Reviewer:**
   ```bash
   git diff -- \
     poc/voice-agent/src/core/db_config.py \
     poc/voice-agent/src/core/external_acceptance.py \
     poc/voice-agent/tests/test_phase2c_postgres.py \
     poc/voice-agent/tests/test_phase2d_persistence_stress.py \
     poc/voice-agent/tests/test_postgres_isolation_guard.py
   ```

---

## 2. Controls for Reviewer Verification

### A. Destructive-Test Opt-In (`DESTRUCTIVE_TEST_OPT_IN_ENV`)
- `assert_isolated_test_db_url()` requires `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB == "1"` exactly (`require_destructive_opt_in=True`).
- Missing, empty, `"true"`, or `"yes"` fails closed with `RuntimeDatabaseIdentityError("SAFETY ABORT: ...")`.

### B. Connection-Target Isolation (`assert_isolated_test_db_url` & `parse_db_target`)
- Requires loopback host (`127.0.0.1`, `localhost`, `::1`, or IPv4-mapped loopback), exact port `5433` (`ISOLATED_TEST_DB_PORT`), and exact database name `nexus_integration_test` (`ISOLATED_TEST_DB_NAME`).
- Uses `re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", ...)` in `_validate_conninfo`, `parse_db_target`, and `assert_isolated_test_db_url` so keyword-value conninfo passwords containing `://` are not misparsed as URIs.
- Normalizes `parsed.hostname` and `parsed.path` with `urllib.parse.unquote()` to prevent percent-encoded collision evasion (e.g. `nexus_integration_%74est`).
- Rejects DNS hostnames, `0.0.0.0`, multi-host URIs (`host1,host2`), and duplicate `host`/`port`/`dbname` keys.
- Rejects collisions with `NEXUS_DB_RUNTIME_URL`, `NEXUS_DB_MAINTENANCE_URL`, or `NEXUS_DB_MIGRATION_URL` after host normalization.

### C. Environment-Variable & Libpq Parameter Overrides
- Blocks libpq override env vars (`_BLOCKED_PG_ENV_VARS`): `PGHOST`, `PGHOSTADDR`, `PGPORT`, `PGDATABASE`, `PGSERVICE`, `PGSERVICEFILE`, `PGSYSCONFDIR`.
- Blocks URI query overrides (`_BLOCKED_QUERY_KEYS`: `host`, `hostaddr`, `port`, `dbname`, `service`, `passfile`) and keyword-conninfo `hostaddr=`, `service=`, `passfile=`.
- `_run_postgres_acceptance()` in `external_acceptance.py` strips runtime/maintenance/migration URLs and all `7` blocked `PG*` env vars (including `PGSYSCONFDIR`) from the child `pytest` environment.

### D. Same-Connection Scratch Marker Validation & Fail-Closed Fixtures (`assert_scratch_db_marker_on_connection`)
- Executes `SELECT marker_value FROM nexus_scratch_marker WHERE marker_key = 'isolated_integration_test' LIMIT 1;` on the **same connection** before any `TRUNCATE`, `DELETE`, or `init_schema` write.
- Accepts both tuple rows and dict rows (`{"marker_value": ...}`).
- Requires exact value `NEXUS_EPHEMERAL_SCRATCH_DB`; fails closed if table/row is absent or query errors.
- Tests **never** create `nexus_scratch_marker`; an operator must provision it manually on the ephemeral scratch DB.
- `test_phase2d_persistence_stress.py` (`pg_repo`) verifies `assert_scratch_db_marker_on_connection(conn)` on a raw connection **before** `PostgresTelephonyRepository(..., init_schema=True)` runs, re-raises `DatabaseIdentityError` (never swallowed into `pytest.skip`), and redacts unreachable-DB skip messages via `redact_exception_message`.
- `test_phase2c_postgres.py` (`pg_repo`) re-raises `DatabaseIdentityError` and redacts skip messages via `redact_db_url` and `redact_exception_message`.

### E. Residual Tunnel / Proxy Risks (Reviewer Focus)
1. **SSH / Cloud Port-Forwarding on `127.0.0.1:5433`:** If an operator runs an SSH/OCI bastion tunnel forwarding `127.0.0.1:5433` to a remote DB also named `nexus_integration_test` that happens to contain `nexus_scratch_marker`, URL-level loopback checks cannot distinguish a tunnel from a local container. Mitigation relies on **never** creating `nexus_scratch_marker` on any shared, staging, or production DB.
2. **PgBouncer / Connection Proxy Mapping:** A local PgBouncer listening on `127.0.0.1:5433` could alias virtual DB name `nexus_integration_test` to a different backend database. Same-connection `nexus_scratch_marker` verification mitigates this only if the backend DB itself lacks the marker.
3. **TOCTOU Between Marker Check and Test Body:** Each test file calls `assert_scratch_db_marker_on_connection(conn)` on the opened connection; reviewer should confirm no secondary pool/connection opens without passing through the helper.

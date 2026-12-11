# Independent PostgreSQL Destructive-Test Security Review Report

**Review Date:** 2026-12-06  
**Reviewer:** Independent `research` subagent (`d5ddb1ae-cf7e-4ec4-b8e1-09bbc2d9364d`, read-only)  
**Explicit Conclusion:** **`APPROVED WITH CONDITIONS`**

> **Safety Compliance:** No database connections were opened, `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB` was not set, no infrastructure or scratch database was provisioned, no destructive tests were executed, and no credentials or secrets were exposed.

---

## 1. Files and Diff Reviewed
- `poc/voice-agent/src/core/db_config.py` (including `L290–L446`)
- `poc/voice-agent/src/core/external_acceptance.py` (`check_postgres_prereqs`, `_run_postgres_acceptance`)
- All six PostgreSQL test files:
  - `poc/voice-agent/tests/test_phase2c_postgres.py`
  - `poc/voice-agent/tests/test_phase2d_persistence_stress.py`
  - `poc/voice-agent/tests/test_stage3f3_postgres.py`
  - `poc/voice-agent/tests/test_stage3h3_postgres.py`
  - `poc/voice-agent/tests/test_stage3h4_postgres.py`
  - `poc/voice-agent/tests/test_stage3h5_postgres.py`
- `poc/voice-agent/tests/test_postgres_isolation_guard.py` (`11` tests)
- `poc/voice-agent/tests/test_stage3k_external_acceptance.py` (`13` tests)
- Complete 5-file `git diff` across `db_config.py`, `external_acceptance.py`, `test_phase2c_postgres.py`, `test_phase2d_persistence_stress.py`, and `test_postgres_isolation_guard.py`.

---

## 2. Review Methodology & Required Security Checks

1. **Exact opt-in `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1` — `PASS`**
   - `db_config.py:380` enforces `source_env.get(DESTRUCTIVE_TEST_OPT_IN_ENV) != "1"`.
   - `external_acceptance.py:104, 290-291` checks the opt-in and enforces `require_destructive_opt_in=True` before running Postgres tests.
   - All six PostgreSQL test files call `assert_isolated_test_db_url(...)`.
2. **Loopback, port `5433`, database `nexus_integration_test` enforcement — `PASS`**
   - `db_config.py:300-313, 393-405` validates `raw_host` before normalization (`localhost`, `127.0.0.0/8`, `::1`, `::ffff:127.0.0.0/104`), rejects DNS names and `0.0.0.0`, enforces `port == 5433` and `dbname == "nexus_integration_test"`, and checks collisions against `NEXUS_DB_RUNTIME_URL`, `NEXUS_DB_MAINTENANCE_URL`, and `NEXUS_DB_MIGRATION_URL` (`L407-416`).
3. **URI parsing, percent-encoding, env overrides, libpq params — `PASS WITH GAPS` (Finding M3, L3)**
   - `re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", ...)` prevents KV passwords containing `://` from being misparsed as URIs.
   - `unquote(...)` normalizes URI `hostname`/`path`; `parse_qs(...)` blocks `host`, `hostaddr`, `port`, `dbname`, `service`, `passfile`.
   - `_BLOCKED_PG_ENV_VARS` blocks `PGHOST`, `PGHOSTADDR`, `PGPORT`, `PGDATABASE`, `PGSERVICE`, `PGSERVICEFILE`, `PGSYSCONFDIR`, but omits `PGPASSFILE` and `PGOPTIONS` (M3).
4. **Scratch marker validation on same connection BEFORE destructive ops or schema init — `GAPS FOUND` (Findings M1, M2, L1)**
   - `test_phase2d_persistence_stress.py:98-99` checks `assert_scratch_db_marker_on_connection` on a raw connection before `PostgresTelephonyRepository`, but `test_stage3f3/3h3/3h4/3h5_postgres.py` construct `PostgresModelRepository` (opening a `ConnectionPool` and running `verify_runtime_identity`) **before** calling `assert_scratch_db_marker_on_connection`.
5. **`DatabaseIdentityError` fails closed (not converted to `pytest.skip`) — `PASS`**
   - `test_phase2c_postgres.py:73-74` and `test_phase2d_persistence_stress.py:103-104` re-raise `DatabaseIdentityError` before `except Exception: pytest.skip(...)`.
6. **Secret values and connection details redacted from diagnostics — `PASS WITH MINOR GAP` (Finding L2)**
   - `db_config.py`, `external_acceptance.py`, and `test_phase2c`/`2d` skip messages redact URLs/secrets; spawned worker exceptions in `test_phase2d` omit `redact_exception_message` (L2).
7. **Secondary connections and connection pools cannot bypass marker validation — `GAPS FOUND` (Findings M1, M2)**
   - Secondary pools/repos and spawned worker processes do not re-verify the scratch marker.

---

## 3. Findings Classified by Severity

### `[MEDIUM]` M1 — `PostgresModelRepository` & `ConnectionPool` Initialized Before Scratch Marker Check
- **Locations:** `test_stage3f3_postgres.py:61-64`, `test_stage3h3_postgres.py:100-103`, `test_stage3h4_postgres.py:100-102`, `test_stage3h5_postgres.py:87-89`
- **Details:** Each file instantiates `PostgresModelRepository(app_url, ...)`—which connects and opens a `ConnectionPool` (`src/core/model_persistence.py:674-691`)—before calling `assert_scratch_db_marker_on_connection`. In `test_stage3h3/3h4/3h5`, the check also runs on `_get_connection()` (a separate direct `psycopg.connect`) rather than `_pool`. In `test_stage3f3_postgres.py:64`, `maint_repo` never checks `assert_scratch_db_marker_on_connection`.
- **Reproduction:** Point `NEXUS_DB_TEST_URL` at a `127.0.0.1:5433/nexus_integration_test` DB lacking `nexus_scratch_marker`. `PostgresModelRepository` opens a `ConnectionPool` and executes `verify_runtime_identity` before the marker check aborts.
- **Required Remediation:** Verify `assert_scratch_db_marker_on_connection(conn)` on a raw `psycopg.connect(url, autocommit=True)` connection **before** instantiating `PostgresModelRepository` (and check `maint_url` in `test_stage3f3_postgres.py`).

### `[MEDIUM]` M2 — Secondary Pools & Spawned Worker Processes Bypass Marker/URL Validation
- **Locations:** `test_phase2d_persistence_stress.py:44-89, 310, 341`; `test_stage3f3_postgres.py:210`
- **Details:** Spawned multiprocessing workers (`_proc_acquire_lock`, `_proc_register_idemp`, `_proc_record_webhook`, `_proc_hold_lock_and_die`) and secondary repos (`fresh_repo`, `repo`, `second_conn_repo`) construct `PostgresTelephonyRepository`/`PostgresModelRepository` without re-validating `assert_isolated_test_db_url` or `assert_scratch_db_marker_on_connection` (`second_conn_repo` is also unclosed).
- **Reproduction:** Invoke a worker helper or secondary pool after a proxy/tunnel target swap (TOCTOU); the secondary pool connects without marker verification.
- **Required Remediation:** Re-run `assert_isolated_test_db_url` and raw-connection `assert_scratch_db_marker_on_connection` in child workers and before creating secondary pools (or enforce via a test-mode `ConnectionPool` `configure` callback), and close `second_conn_repo`.

### `[MEDIUM]` M3 — `PGPASSFILE` (and `PGOPTIONS`) Not Blocked or Scrubbed
- **Locations:** `src/core/db_config.py:296`, `src/core/external_acceptance.py:295-306`
- **Details:** `passfile` is blocked in URIs and KV conninfo, and `PGSERVICEFILE`/`PGSYSCONFDIR` are blocked in `_BLOCKED_PG_ENV_VARS`, but `PGPASSFILE` (and `PGOPTIONS`) are neither blocked in `_BLOCKED_PG_ENV_VARS` nor scrubbed in `_run_postgres_acceptance`.
- **Reproduction:** Set `PGPASSFILE=/tmp/pgpass` alongside valid `NEXUS_DB_TEST_URL` and `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1`; `assert_isolated_test_db_url` passes and `PGPASSFILE` reaches the pytest subprocess.
- **Required Remediation:** Add `"PGPASSFILE"` (and `"PGOPTIONS"`) to `_BLOCKED_PG_ENV_VARS` and `external_acceptance.py` `scrubbed_env`.

### `[LOW]` L1 — `test_phase2c_postgres.py` Checks Marker on `migration_uri` Only
- **Location:** `test_phase2c_postgres.py:57-72`
- **Required Remediation:** Also verify `assert_scratch_db_marker_on_connection` on `runtime_uri` before instantiating `PostgresTelephonyRepository(runtime_uri)`.

### `[LOW]` L2 — Unredacted Worker Exceptions in `test_phase2d_persistence_stress.py`
- **Location:** `test_phase2d_persistence_stress.py:51-52, 62-63, 73-74, 85-86`
- **Required Remediation:** Wrap `e` with `redact_exception_message(e)` before putting on `out_q` / `pipe_conn`.

### `[LOW]` L3 — Minor URI `#fragment` / KV Quote-Escaping Differentials (Fail-Closed)
- **Location:** `src/core/db_config.py:327, 350-352`
- **Required Remediation:** Optionally reject `#` in URI `path`/`query` in `parse_db_target`.

---

## 4. Mandatory Residual-Risk Assessment

- **SSH / Cloud Port-Forwarding on `127.0.0.1:5433` (`INFO`):** `assert_isolated_test_db_url` inspects only the connection string and cannot distinguish a local container from an SSH/bastion tunnel bound to `127.0.0.1:5433`. Defense relies on `assert_scratch_db_marker_on_connection` and ensuring `nexus_scratch_marker` is **never** created on shared, staging, or production databases.
- **PgBouncer / Proxy Database Identity Remapping (`INFO`):** A local proxy on `127.0.0.1:5433` mapping `dbname=nexus_integration_test` to a different backend DB bypasses URL checks. Defense relies on same-connection `nexus_scratch_marker` verification on every connection/pool.
- **TOCTOU & Secondary Connections (`INFO`):** Checking the marker once per fixture rather than on pool checkout/connection creation leaves a TOCTOU window if a proxy target changes or secondary pools/child processes are spawned (remediated by M1/M2).

---

## 5. Conclusion & Conditions for Final Approval

**Conclusion: `APPROVED WITH CONDITIONS`**

Before any live destructive PostgreSQL test run is authorized:
1. Remediate **M1** (pre-`PostgresModelRepository` raw-connection marker check in `test_stage3f3`/`3h3`/`3h4`/`3h5`, plus `maint_url` in `3f3`).
2. Remediate **M2** (marker/URL checks in `test_phase2d` child workers and secondary pools in `test_phase2d`/`3f3`).
3. Remediate **M3** (block and scrub `PGPASSFILE` and `PGOPTIONS`).
4. Re-run `test_postgres_isolation_guard.py` and `test_stage3k_external_acceptance.py` offline and confirm all checks pass.

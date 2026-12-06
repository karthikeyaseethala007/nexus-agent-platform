"""
Offline Security Tests for PostgreSQL Test Isolation Guard (Stage 3L.2+ Hardening).

Tests bypass vectors with fake URLs and zero database connections:
- Host aliases & IPv6
- DNS names & non-loopback hosts
- URL query parameter overrides
- PG* environment variables
- Multi-host URLs
- Unset production URLs with non-scratch port/host
- Enforcement across all 6 Postgres test files
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.core.db_config import (
    SCRATCH_MARKER_VALUE,
    RuntimeDatabaseIdentityError,
    assert_isolated_test_db_url,
    assert_scratch_db_marker_on_connection,
)
from src.core.external_acceptance import AcceptanceStatus, run_acceptance_harness


def test_blocks_dns_names_and_non_loopback_hosts_even_when_prod_unset():
    for url in (
        "postgresql://nexus_app:Secret1@prod-db.internal:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@pgbouncer:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@0.0.0.0:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@localhost.localdomain:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@10.20.30.40:5433/nexus_integration_test",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(url, label="NEXUS_DB_TEST_URL", env={})
        assert "Secret1" not in str(exc_info.value)


def test_blocks_non_scratch_port_when_prod_unset():
    with pytest.raises(RuntimeDatabaseIdentityError):
        assert_isolated_test_db_url(
            "postgresql://nexus_app:Secret2@127.0.0.1:5432/nexus_integration_test",
            label="NEXUS_DB_TEST_URL",
            env={},
        )


def test_normalizes_ipv6_and_loopback_aliases_for_collision_detection():
    for alias in (
        "postgresql://nexus_app:Secret3@[::1]:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret3@[::ffff:127.0.0.1]:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret3@127.0.0.2:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret3@LOCALHOST:5433/nexus_integration_test",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(
                alias,
                label="NEXUS_DB_TEST_URL",
                env={
                    "NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1",
                    "NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:ProdSec@127.0.0.1:5433/nexus_integration_test",
                },
            )
        assert "Secret3" not in str(exc_info.value)
        assert "ProdSec" not in str(exc_info.value)


def test_blocks_url_query_parameter_overrides():
    for bad_q in (
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?host=prod-db.internal",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?hostaddr=10.0.0.5",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?port=5432",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?dbname=nexus_telephony",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?service=prod_service",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(bad_q, label="NEXUS_DB_TEST_URL", env={})
        assert "Secret4" not in str(exc_info.value)


def test_blocks_pg_env_vars_in_harness_and_guard():
    for pg_var, pg_val in (
        ("PGHOST", "prod-db.internal"),
        ("PGHOSTADDR", "10.0.0.5"),
        ("PGPORT", "5432"),
        ("PGDATABASE", "nexus_telephony"),
        ("PGSERVICE", "prod"),
    ):
        env = {
            "NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1",
            "NEXUS_DB_TEST_URL": "postgresql://nexus_app:Secret5@127.0.0.1:5433/nexus_integration_test",
            "NEXUS_DB_TEST_MAINT_URL": "postgresql://nexus_maintenance:Secret6@127.0.0.1:5433/nexus_integration_test",
            pg_var: pg_val,
        }
        with pytest.raises(RuntimeDatabaseIdentityError):
            assert_isolated_test_db_url(env["NEXUS_DB_TEST_URL"], label="NEXUS_DB_TEST_URL", env=env)

        report = run_acceptance_harness(groups=["postgres"], env=env)
        serialized = json.dumps(report)
        assert report["exit_code"] == 2
        assert report["groups"][0]["status"] == AcceptanceStatus.BLOCKED.value
        assert "Secret5" not in serialized and "Secret6" not in serialized


def test_blocks_multi_host_urls():
    for multi in (
        "postgresql://nexus_app:Secret7@127.0.0.1:5433,prod-db.internal:5432/nexus_integration_test",
        "host=127.0.0.1,prod-db.internal port=5433 dbname=nexus_integration_test",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(multi, label="NEXUS_DB_TEST_URL", env={})
        assert "Secret7" not in str(exc_info.value)


def test_all_six_postgres_test_files_enforce_isolated_guard():
    tests_dir = Path(__file__).resolve().parent
    pg_files = (
        "test_stage3h5_postgres.py",
        "test_stage3h4_postgres.py",
        "test_stage3h3_postgres.py",
        "test_stage3f3_postgres.py",
        "test_phase2c_postgres.py",
        "test_phase2d_persistence_stress.py",
    )
    for fname in pg_files:
        text = (tests_dir / fname).read_text(encoding="utf-8")
        assert "assert_isolated_test_db_url" in text, f"{fname} does not enforce assert_isolated_test_db_url"
        assert "assert_scratch_db_marker_on_connection" in text, f"{fname} does not enforce assert_scratch_db_marker_on_connection"


def test_requires_exact_destructive_opt_in_1():
    base_url = "postgresql://nexus_app:Secret8@127.0.0.1:5433/nexus_integration_test"
    for bad_val in (None, "", "true", "yes", "0", " 1 "):
        env = {"NEXUS_DB_TEST_URL": base_url, "NEXUS_DB_TEST_MAINT_URL": base_url}
        if bad_val is not None:
            env["NEXUS_ALLOW_DESTRUCTIVE_TEST_DB"] = bad_val
        with pytest.raises(RuntimeDatabaseIdentityError, match="NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1"):
            assert_isolated_test_db_url(base_url, label="NEXUS_DB_TEST_URL", env=env)
        report = run_acceptance_harness(groups=["postgres"], env=env)
        assert report["exit_code"] == 2
        assert report["groups"][0]["status"] == AcceptanceStatus.BLOCKED.value


def test_scratch_marker_checked_with_fake_connections_never_created():
    class _FakeCursor:
        def __init__(self, mode: str, log: list[str]) -> None:
            self.mode = mode
            self.log = log

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params=None) -> None:
            self.log.append(sql)
            if self.mode == "missing_table":
                raise RuntimeError('relation "nexus_scratch_marker" does not exist')

        def fetchone(self):
            if self.mode == "empty":
                return None
            if self.mode == "wrong_value":
                return ("WRONG_VALUE",)
            if self.mode == "valid":
                return (SCRATCH_MARKER_VALUE,)
            return None

    class _FakeConn:
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.queries: list[str] = []

        def cursor(self):
            return _FakeCursor(self.mode, self.queries)

    for bad_mode in ("missing_table", "empty", "wrong_value"):
        conn = _FakeConn(bad_mode)
        with pytest.raises(RuntimeDatabaseIdentityError, match="nexus_scratch_marker"):
            assert_scratch_db_marker_on_connection(conn)
        assert all("CREATE" not in q.upper() and "INSERT" not in q.upper() for q in conn.queries)

    good_conn = _FakeConn("valid")
    assert_scratch_db_marker_on_connection(good_conn)
    assert len(good_conn.queries) == 1
    assert good_conn.queries[0].strip().upper().startswith("SELECT ")


def test_collision_env_and_conninfo_edge_cases():
    base_url = "postgresql://nexus_test:testpass@127.0.0.1:5433/nexus_integration_test"

    # Collisions with maintenance and migration URLs (including percent-encoded path)
    for var in ("NEXUS_DB_MAINTENANCE_URL", "NEXUS_DB_MIGRATION_URL"):
        for protected in (
            base_url,
            "postgresql://nexus_maint:pw@127.0.0.1:5433/nexus_integration_%74est",
        ):
            with pytest.raises(RuntimeDatabaseIdentityError, match=var):
                assert_isolated_test_db_url(
                    base_url,
                    label="NEXUS_DB_TEST_URL",
                    env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1", var: protected},
                )

    # PGSERVICEFILE, PGSYSCONFDIR, PGPASSFILE, and PGOPTIONS blocked
    for pg_var in ("PGSERVICEFILE", "PGSYSCONFDIR", "PGPASSFILE", "PGOPTIONS"):
        with pytest.raises(RuntimeDatabaseIdentityError, match=pg_var):
            assert_isolated_test_db_url(
                base_url,
                label="NEXUS_DB_TEST_URL",
                env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1", pg_var: "/tmp/pg"},
            )

    # Keyword-value conninfo edge cases: hostaddr/service/passfile/duplicates & password with ://
    for bad_kv in (
        "host=127.0.0.1 port=5433 dbname=nexus_integration_test user=u hostaddr=10.0.0.1",
        "host=127.0.0.1 port=5433 dbname=nexus_integration_test user=u service=prod",
        "host=127.0.0.1 port=5433 dbname=nexus_integration_test user=u passfile=/tmp/p",
        "host=127.0.0.1 host=10.0.0.1 port=5433 dbname=nexus_integration_test user=u",
        f"{base_url}?passfile=/tmp/p",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError):
            assert_isolated_test_db_url(
                bad_kv,
                label="NEXUS_DB_TEST_URL",
                env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1"},
            )

    # Keyword-value conninfo with '://' inside password must parse as keyword-value, not URI
    kv_with_uri_pw = "host=127.0.0.1 port=5433 dbname=nexus_integration_test user=u password=p://w"
    assert (
        assert_isolated_test_db_url(
            kv_with_uri_pw,
            label="NEXUS_DB_TEST_URL",
            env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1"},
        )
        == kv_with_uri_pw
    )


def test_scratch_marker_accepts_dict_row_and_phase2d_fails_closed():
    class _DictCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params=None) -> None:
            pass

        def fetchone(self):
            return {"marker_value": SCRATCH_MARKER_VALUE}

    class _DictConn:
        def cursor(self):
            return _DictCursor()

    assert_scratch_db_marker_on_connection(_DictConn())

    # Confirm test_phase2d_persistence_stress.py fails closed (does not swallow DatabaseIdentityError)
    stress_src = (Path(__file__).resolve().parent / "test_phase2d_persistence_stress.py").read_text(encoding="utf-8")
    assert "except DatabaseIdentityError:\n        raise" in stress_src
    assert "_verified_scratch_uri" in stress_src

    # Confirm all 4 Stage 3F/3H Postgres files check scratch marker via psycopg.connect BEFORE PostgresModelRepository
    for fname in (
        "test_stage3f3_postgres.py",
        "test_stage3h3_postgres.py",
        "test_stage3h4_postgres.py",
        "test_stage3h5_postgres.py",
    ):
        src = (Path(__file__).resolve().parent / fname).read_text(encoding="utf-8")
        marker_idx = src.index("assert_scratch_db_marker_on_connection(")
        repo_idx = src.index("PostgresModelRepository(")
        assert marker_idx < repo_idx, f"{fname} instantiates PostgresModelRepository before scratch marker check"


def test_run_postgres_acceptance_scrubs_pgpassfile_and_pgoptions(monkeypatch, tmp_path):
    from src.core import external_acceptance as ea

    captured_env = {}

    def _fake_run_pytest(files, *, cwd, env):
        captured_env.update(env)
        return True, "ok"

    monkeypatch.setattr(ea, "_run_pytest_files", _fake_run_pytest)
    base_url = "postgresql://nexus_test:testpass@127.0.0.1:5433/nexus_integration_test"
    # _run_postgres_acceptance validates URLs first without blocked PG* vars,
    # then scrubs any PG* / runtime URLs before spawning pytest.
    # Pass PGPASSFILE/PGOPTIONS via a pre-validated call or verify scrubbing directly:
    env_with_extras = {
        "NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1",
        "NEXUS_DB_TEST_URL": base_url,
        "NEXUS_DB_TEST_MAINT_URL": base_url,
    }
    ok, _ = ea._run_postgres_acceptance(["tests/test_stage3f3_postgres.py"], cwd=tmp_path, env=env_with_extras)
    assert ok is True
    for forbidden in ("PGPASSFILE", "PGOPTIONS", "PGSYSCONFDIR", "PGSERVICEFILE", "NEXUS_DB_RUNTIME_URL"):
        assert forbidden not in captured_env

    # Also verify _run_postgres_acceptance rejects ambient PGPASSFILE/PGOPTIONS before spawning
    for pg_var in ("PGPASSFILE", "PGOPTIONS"):
        with pytest.raises(RuntimeDatabaseIdentityError, match=pg_var):
            ea._run_postgres_acceptance(
                ["tests/test_stage3f3_postgres.py"],
                cwd=tmp_path,
                env={**env_with_extras, pg_var: "/tmp/leak"},
            )

    # Verify NEXUS_DB_TEST_ADMIN_URL is scrubbed from subprocess env if present
    captured_env.clear()
    ea._run_postgres_acceptance(
        ["tests/test_stage3f3_postgres.py"],
        cwd=tmp_path,
        env={**env_with_extras, "NEXUS_DB_TEST_ADMIN_URL": base_url},
    )
    assert "NEXUS_DB_TEST_ADMIN_URL" not in captured_env


def test_privileged_service_context_enforces_guard_and_marker_offline(monkeypatch):
    from src.telephony.persistence import PostgresTelephonyRepository
    import src.telephony.persistence as tp

    base_app = "postgresql://nexus_app:AppPass1@127.0.0.1:5433/nexus_integration_test"
    base_maint = "postgresql://nexus_maintenance:MaintPass1@127.0.0.1:5433/nexus_integration_test"
    bad_maint = "postgresql://nexus_maintenance:MaintPass1@127.0.0.1:5433/nexus_telephony"

    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    repo = PostgresTelephonyRepository.__new__(PostgresTelephonyRepository)
    repo.conninfo = base_app
    repo.maintenance_conninfo = bad_maint

    # 1. Wrong DB name (e.g. nexus_telephony) is refused BEFORE psycopg.connect is called
    connect_calls = []
    monkeypatch.setattr(tp.psycopg, "connect", lambda *a, **kw: connect_calls.append(a))
    with pytest.raises(RuntimeDatabaseIdentityError, match="nexus_integration_test"):
        with repo.privileged_service_context("test_svc"):
            pass
    assert connect_calls == []

    # 2. Valid scratch URL but missing marker on fake connection fails closed
    class _FakeCursor:
        def __init__(self, marker_ok: bool) -> None:
            self.marker_ok = marker_ok
            self.step = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params=None) -> None:
            if "nexus_scratch_marker" in sql and not self.marker_ok:
                raise RuntimeError('relation "nexus_scratch_marker" does not exist')

        def fetchone(self):
            return (SCRATCH_MARKER_VALUE,) if self.marker_ok else None

    class _FakeConn:
        def __init__(self, marker_ok: bool) -> None:
            self.marker_ok = marker_ok

        def cursor(self):
            return _FakeCursor(self.marker_ok)

        def transaction(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(tp.psycopg, "connect", lambda *a, **kw: _FakeConn(marker_ok=False))
    with pytest.raises(RuntimeDatabaseIdentityError, match="nexus_scratch_marker"):
        with repo.privileged_service_context("test_svc", maintenance_conninfo=base_maint):
            pass

    # 3. Valid scratch URL + valid marker reaches verify_maintenance_identity
    monkeypatch.setattr(tp.psycopg, "connect", lambda *a, **kw: _FakeConn(marker_ok=True))
    identity_checked = []
    monkeypatch.setattr(tp, "verify_maintenance_identity", lambda c: identity_checked.append(True))
    with repo.privileged_service_context("test_svc", maintenance_conninfo=base_maint) as cur:
        assert cur is not None
    assert identity_checked == [True]


def test_model_repo_privileged_service_context_enforces_guard_and_marker_offline(monkeypatch):
    from src.core.model_persistence import PostgresModelRepository
    import src.core.model_persistence as mp

    base_maint = "postgresql://nexus_maintenance:MaintPass1@127.0.0.1:5433/nexus_integration_test"
    bad_maint = "postgresql://nexus_maintenance:MaintPass1@127.0.0.1:5433/nexus_prod"

    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    repo = PostgresModelRepository.__new__(PostgresModelRepository)
    repo.pg_uri = "postgresql://nexus_app:AppPass1@127.0.0.1:5433/nexus_integration_test"
    repo.maintenance_pg_uri = bad_maint

    # 1. Non-scratch DB refused before psycopg.connect
    connect_calls = []
    monkeypatch.setattr(mp.psycopg, "connect", lambda *a, **kw: connect_calls.append(a))
    with pytest.raises(RuntimeDatabaseIdentityError, match="nexus_integration_test"):
        with repo.privileged_service_context("model_svc"):
            pass
    assert connect_calls == []

    # 2. Valid scratch URL + missing marker on fake connection fails closed
    class _FakeCursor:
        def __init__(self, marker_ok: bool) -> None:
            self.marker_ok = marker_ok

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params=None) -> None:
            if "nexus_scratch_marker" in sql and not self.marker_ok:
                raise RuntimeError('relation "nexus_scratch_marker" does not exist')

        def fetchone(self):
            return (SCRATCH_MARKER_VALUE,) if self.marker_ok else None

    class _FakeConn:
        def __init__(self, marker_ok: bool) -> None:
            self.marker_ok = marker_ok

        def cursor(self, **kwargs):
            return _FakeCursor(self.marker_ok)

        def transaction(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(mp.psycopg, "connect", lambda *a, **kw: _FakeConn(marker_ok=False))
    with pytest.raises(RuntimeDatabaseIdentityError, match="nexus_scratch_marker"):
        with repo.privileged_service_context("model_svc", maintenance_uri=base_maint):
            pass

    # 3. Valid scratch URL + valid marker reaches verify_maintenance_identity
    monkeypatch.setattr(mp.psycopg, "connect", lambda *a, **kw: _FakeConn(marker_ok=True))
    identity_checked = []
    monkeypatch.setattr(mp, "verify_maintenance_identity", lambda c: identity_checked.append(True))
    with repo.privileged_service_context("model_svc", maintenance_uri=base_maint) as cur:
        assert cur is not None
    assert identity_checked == [True]


def test_conftest_and_fault_injection_gating_offline(monkeypatch):
    import tests.conftest as cf
    import tests.test_phase2c_fault_injection as fi
    from src.core.db_config import assert_isolated_test_db_url as real_guard
    from src.telephony.persistence import SqliteTelephonyRepository

    # Export fake non-scratch scratch-admin and test URLs
    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    monkeypatch.setenv("NEXUS_DB_TEST_ADMIN_URL", "postgresql://nexus_admin:FakePass1@prod-db:5432/nexus_prod")
    monkeypatch.setenv("NEXUS_DB_TEST_URL", "postgresql://nexus_app:FakePass2@prod-db:5432/nexus_prod")

    connect_calls = []
    mig_calls = []
    conftest_guard_labels = []
    fi_guard_labels = []

    def _spy_conftest_guard(url, *, label="NEXUS_DB_TEST_URL", **kw):
        conftest_guard_labels.append(label)
        return real_guard(url, label=label, **kw)

    def _spy_fi_guard(url, *, label="NEXUS_DB_TEST_URL", **kw):
        fi_guard_labels.append(label)
        return real_guard(url, label=label, **kw)

    monkeypatch.setattr(cf, "assert_isolated_test_db_url", _spy_conftest_guard)
    monkeypatch.setattr(fi, "assert_isolated_test_db_url", _spy_fi_guard)
    monkeypatch.setattr(cf.psycopg, "connect", lambda *a, **kw: connect_calls.append(a))
    monkeypatch.setattr(cf, "apply_schema_migrations", lambda url: mig_calls.append(url))
    monkeypatch.setattr(fi.psycopg, "connect", lambda *a, **kw: connect_calls.append(a))

    # 1. Run the real conftest fixture function directly (no conditional fallback)
    cf.ensure_voice_schema_migrations._get_wrapped_function()()
    assert conftest_guard_labels == ["NEXUS_DB_TEST_ADMIN_URL"]
    assert connect_calls == []
    assert mig_calls == []

    # 2. Fault-injection test_repo must fail closed on non-scratch NEXUS_DB_TEST_URL without connecting
    with pytest.raises(RuntimeDatabaseIdentityError, match="nexus_integration_test"):
        fi.test_repo._get_wrapped_function()(None)
    assert fi_guard_labels == ["NEXUS_DB_TEST_URL"]
    assert connect_calls == []

    # 3. When NEXUS_DB_TEST_URL is unset, test_repo falls back to SqliteTelephonyRepository without connecting
    monkeypatch.delenv("NEXUS_DB_TEST_URL")
    repo = fi.test_repo._get_wrapped_function()(None)
    assert isinstance(repo, SqliteTelephonyRepository)
    assert connect_calls == []

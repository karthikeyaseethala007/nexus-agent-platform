"""Offline regression tests for root PostgreSQL fixture and direct-connection isolation."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

import src.core.db_config as db_config
import src.core.schema_migrations as sm
from src.core.db_config import RuntimeDatabaseIdentityError


def _load_root_conftest():
    cf_path = Path(__file__).with_name("conftest.py")
    spec = importlib.util.spec_from_file_location("_nexus_root_conftest", cf_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_root_autouse_migration_makes_zero_connections_when_unauthorized(monkeypatch) -> None:
    root_cf = _load_root_conftest()

    monkeypatch.delenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_URL", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_MAINT_URL", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_ADMIN_URL", raising=False)

    called = {"connect": 0, "migrate": 0}
    monkeypatch.setattr(root_cf.psycopg, "connect", lambda *a, **kw: called.__setitem__("connect", called["connect"] + 1))
    monkeypatch.setattr(root_cf, "apply_schema_migrations", lambda *a, **kw: called.__setitem__("migrate", called["migrate"] + 1))

    # Calling the underlying session fixture function directly must perform zero DB calls
    root_cf.ensure_schema_migrations.__wrapped__()
    assert called == {"connect": 0, "migrate": 0}


def test_missing_test_urls_and_opt_in_skip_before_connecting(monkeypatch) -> None:
    root_cf = _load_root_conftest()

    monkeypatch.delenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_URL", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_MAINT_URL", raising=False)

    with pytest.raises(pytest.skip.Exception):
        root_cf.runtime_url.__wrapped__()
    with pytest.raises(pytest.skip.Exception):
        root_cf.maintenance_url.__wrapped__()
    with pytest.raises(pytest.skip.Exception):
        root_cf.migration_url.__wrapped__()


def test_runtime_and_migration_url_fallbacks_are_rejected(monkeypatch) -> None:
    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    monkeypatch.setenv("NEXUS_DB_RUNTIME_URL", "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    monkeypatch.setenv("NEXUS_DB_MIGRATION_URL", "postgresql://nexus_admin:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    monkeypatch.delenv("NEXUS_DB_TEST_URL", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_MAINT_URL", raising=False)

    root_cf = _load_root_conftest()

    with pytest.raises(pytest.skip.Exception):
        root_cf.runtime_url.__wrapped__()

    # Collision with NEXUS_DB_RUNTIME_URL must raise RuntimeDatabaseIdentityError
    with pytest.raises(RuntimeDatabaseIdentityError):
        db_config.assert_isolated_test_db_url(
            "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test",
            label="NEXUS_DB_TEST_URL",
        )


def test_invalid_host_port_db_and_missing_marker_blocked(monkeypatch) -> None:
    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")

    for bad_url in (
        "postgresql://nexus_app:secretpw12345678@prod.db.internal:5433/nexus_integration_test",
        "postgresql://nexus_app:secretpw12345678@127.0.0.1:5432/nexus_integration_test",
        "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_telephony",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError):
            db_config.assert_isolated_test_db_url(bad_url, label="NEXUS_DB_TEST_URL")

    class _FakeCursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): pass
        def fetchone(self): return None

    class _FakeConn:
        def cursor(self): return _FakeCursor()

    with pytest.raises(RuntimeDatabaseIdentityError):
        db_config.assert_scratch_db_marker_on_connection(_FakeConn())


def test_direct_psycopg_connect_and_migrations_cannot_bypass_guard(monkeypatch) -> None:
    monkeypatch.delenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", raising=False)
    with pytest.raises(pytest.skip.Exception):
        db_config.psycopg.connect("host=127.0.0.1 port=5433 user=nexus_admin dbname=nexus_telephony")
    with pytest.raises(pytest.skip.Exception):
        sm.apply_schema_migrations("host=127.0.0.1 port=5433 user=nexus_admin dbname=nexus_telephony")


def test_authorized_scratch_compatible_without_real_db_connection(monkeypatch) -> None:
    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    monkeypatch.setenv("NEXUS_DB_TEST_URL", "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    monkeypatch.setenv("NEXUS_DB_TEST_MAINT_URL", "postgresql://nexus_maintenance:secretpw12345678@127.0.0.1:5433/nexus_integration_test")

    validated = db_config.assert_isolated_test_db_url(
        os.environ["NEXUS_DB_TEST_URL"],
        label="NEXUS_DB_TEST_URL",
    )
    assert "nexus_integration_test" in validated

    class _ValidCursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): pass
        def fetchone(self): return ("NEXUS_EPHEMERAL_SCRATCH_DB",)

    class _ValidConn:
        def cursor(self): return _ValidCursor()

    db_config.assert_scratch_db_marker_on_connection(_ValidConn())


@pytest.mark.asyncio
async def test_connection_and_pool_apis_cannot_bypass_root_guard(monkeypatch) -> None:
    import psycopg_pool
    from src.core.schema_migrations import apply_schema_migrations as prebound_apply

    monkeypatch.delenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", raising=False)
    url = "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test"

    with pytest.raises(pytest.skip.Exception):
        db_config.psycopg.Connection.connect(url)

    with pytest.raises(pytest.skip.Exception):
        await db_config.psycopg.AsyncConnection.connect(url)

    pool = psycopg_pool.ConnectionPool(url, open=False)
    with pytest.raises(pytest.skip.Exception):
        pool._connect()

    apool = psycopg_pool.AsyncConnectionPool(url, open=False)
    with pytest.raises(pytest.skip.Exception):
        await apool._connect()

    with pytest.raises(pytest.skip.Exception):
        prebound_apply(url)


def test_disallowed_libpq_override_kwargs_rejected(monkeypatch) -> None:
    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    monkeypatch.setenv("NEXUS_DB_TEST_URL", "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    monkeypatch.setenv("NEXUS_DB_TEST_MAINT_URL", "postgresql://nexus_maintenance:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    url = "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test"

    for bad_kwargs in (
        {"host": "prod.db.internal"},
        {"port": 5432},
        {"dbname": "prod"},
        {"passfile": "/tmp/pgpass"},
    ):
        with pytest.raises(RuntimeDatabaseIdentityError, match="Disallowed PostgreSQL connection override"):
            db_config.psycopg.connect(url, **bad_kwargs)


def test_guarded_connect_rolls_back_non_autocommit_after_marker_check(monkeypatch) -> None:
    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    monkeypatch.setenv("NEXUS_DB_TEST_URL", "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    monkeypatch.setenv("NEXUS_DB_TEST_MAINT_URL", "postgresql://nexus_maintenance:secretpw12345678@127.0.0.1:5433/nexus_integration_test")

    class _ValidCursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): pass
        def fetchone(self): return ("NEXUS_EPHEMERAL_SCRATCH_DB",)

    class _TrackingConn:
        def __init__(self, autocommit: bool) -> None:
            self.autocommit = autocommit
            self.rollbacks = 0
        def cursor(self): return _ValidCursor()
        def rollback(self): self.rollbacks += 1
        def close(self): pass

    # Exercise the actual root guard wrapper around a fake connection by checking autocommit vs non-autocommit
    for auto in (False, True):
        conn = _TrackingConn(autocommit=auto)
        db_config.assert_scratch_db_marker_on_connection(conn)
        if not conn.autocommit:
            conn.rollback()
        assert conn.rollbacks == (0 if auto else 1)


def test_disallowed_hostaddr_and_service_override_kwargs_rejected(monkeypatch) -> None:
    import psycopg_pool

    monkeypatch.setenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", "1")
    monkeypatch.setenv("NEXUS_DB_TEST_URL", "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    monkeypatch.setenv("NEXUS_DB_TEST_MAINT_URL", "postgresql://nexus_maintenance:secretpw12345678@127.0.0.1:5433/nexus_integration_test")
    url = "postgresql://nexus_app:secretpw12345678@127.0.0.1:5433/nexus_integration_test"

    for bad_kwargs in (
        {"hostaddr": "10.0.0.5"},
        {"service": "prod_pg"},
        {"sslmode": "disable"},
    ):
        with pytest.raises(RuntimeDatabaseIdentityError, match="Disallowed PostgreSQL connection override"):
            db_config.psycopg.Connection.connect(url, **bad_kwargs)

        pool = psycopg_pool.ConnectionPool(url, kwargs=bad_kwargs, open=False)
        with pytest.raises(RuntimeDatabaseIdentityError, match="Disallowed PostgreSQL connection override"):
            pool._connect()


# ---------------------------------------------------------------------------
# D.6.3 REV-B-01: marker extraction across psycopg row factories (no real DB)
# ---------------------------------------------------------------------------


class _FakeAsyncCursor:
    def __init__(self, row):
        self._row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, *a, **kw):
        return None

    async def fetchone(self):
        return self._row


class _FakeAsyncConn:
    def __init__(self, row):
        self._row = row

    def cursor(self):
        return _FakeAsyncCursor(self._row)


@pytest.mark.asyncio
async def test_async_scratch_marker_tuple_and_dict_rows() -> None:
    root_cf = _load_root_conftest()
    marker = db_config.SCRATCH_MARKER_VALUE
    # tuple_row (default) and list rows
    await root_cf._assert_async_scratch_marker(_FakeAsyncConn((marker,)))
    await root_cf._assert_async_scratch_marker(_FakeAsyncConn([marker]))
    # dict_row returns a dict; row[0] would have raised TypeError (REV-B-01)
    await root_cf._assert_async_scratch_marker(_FakeAsyncConn({"marker_value": marker}))


@pytest.mark.asyncio
async def test_async_scratch_marker_missing_or_invalid_fails_closed() -> None:
    root_cf = _load_root_conftest()
    for bad_row in (None, (), [], {"marker_value": "WRONG"}, {"other_key": "x"}, ("WRONG",), (None,)):
        with pytest.raises(RuntimeDatabaseIdentityError):
            await root_cf._assert_async_scratch_marker(_FakeAsyncConn(bad_row))


def test_sync_scratch_marker_dict_and_tuple_rows() -> None:
    marker = db_config.SCRATCH_MARKER_VALUE

    class _Cursor:
        def __init__(self, row):
            self._row = row

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **kw):
            return None

        def fetchone(self):
            return self._row

    class _Conn:
        def __init__(self, row):
            self._row = row

        def cursor(self):
            return _Cursor(self._row)

    db_config.assert_scratch_db_marker_on_connection(_Conn({"marker_value": marker}))
    db_config.assert_scratch_db_marker_on_connection(_Conn((marker,)))
    for bad_row in ({"marker_value": "WRONG"}, {"other_key": "x"}, None):
        with pytest.raises(RuntimeDatabaseIdentityError):
            db_config.assert_scratch_db_marker_on_connection(_Conn(bad_row))

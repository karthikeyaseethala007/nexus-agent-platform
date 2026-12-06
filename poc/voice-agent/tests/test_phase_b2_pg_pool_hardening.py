"""
Offline regression tests for Phase B Priority 2D:
- PostgresModelRepository & PostgresTelephonyRepository ConnectionPool PgBouncer compatibility
  (prepare_threshold=None, ConnectionPool.check_connection, bounded max_lifetime/max_idle/reconnect_timeout)
- Pool wait() failure cleanup (pool.close() called, _pool reset to None, secret redacted)
- Preserved pool sizing, timeout contracts, and fail-closed init_schema guard
"""

from __future__ import annotations

import pytest

from src.core.db_config import RuntimeDatabaseIdentityError
from src.core.kms import LocalDevKMSProvider
from src.core.model_persistence import PostgresModelRepository
from src.telephony.persistence import DatabaseMigrationError, PostgresTelephonyRepository


def test_model_repo_pool_passes_pgbouncer_kwargs_and_preserves_sizing(monkeypatch):
    captured = {}

    class _FakePool:
        check_connection = object()

        def __init__(self, conninfo, **kwargs):
            captured["conninfo"] = conninfo
            captured["kwargs"] = kwargs

        def wait(self, timeout=None):
            captured["wait_timeout"] = timeout

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("src.core.model_persistence.ConnectionPool", _FakePool)
    repo = PostgresModelRepository(
        "postgresql://nexus_app:SuperSecret99@pgbouncer:6432/nexus_telephony?sslmode=require",
        master_kek=b"0" * 32,
        enforce_runtime_identity=False,
        use_pool=True,
        pool_min_size=2,
        pool_max_size=20,
        pool_timeout=10.0,
    )
    assert captured["kwargs"]["min_size"] == 2
    assert captured["kwargs"]["max_size"] == 20
    assert captured["kwargs"]["timeout"] == 10.0
    assert captured["kwargs"]["max_lifetime"] == 1800.0
    assert captured["kwargs"]["max_idle"] == 300.0
    assert captured["kwargs"]["reconnect_timeout"] == 30.0
    assert captured["kwargs"]["check"] is _FakePool.check_connection
    assert captured["kwargs"]["kwargs"] == {"autocommit": False, "prepare_threshold": None}
    assert captured["wait_timeout"] == 10.0
    assert repo._pool is not None


def test_telephony_repo_pool_passes_pgbouncer_kwargs_and_preserves_sizing(monkeypatch):
    captured = {}

    class _FakePool:
        check_connection = object()

        def __init__(self, conninfo, **kwargs):
            captured["conninfo"] = conninfo
            captured["kwargs"] = kwargs

        def wait(self, timeout=None):
            captured["wait_timeout"] = timeout

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("src.telephony.persistence.ConnectionPool", _FakePool)
    repo = PostgresTelephonyRepository(
        "postgresql://nexus_app:SuperSecret99@pgbouncer:6432/nexus_telephony?sslmode=require",
        enforce_runtime_identity=False,
        use_pool=True,
        pool_min_size=5,
        pool_max_size=30,
        pool_timeout=10.0,
    )
    assert captured["kwargs"]["min_size"] == 5
    assert captured["kwargs"]["max_size"] == 30
    assert captured["kwargs"]["timeout"] == 10.0
    assert captured["kwargs"]["max_lifetime"] == 1800.0
    assert captured["kwargs"]["max_idle"] == 300.0
    assert captured["kwargs"]["reconnect_timeout"] == 30.0
    assert captured["kwargs"]["check"] is _FakePool.check_connection
    assert captured["kwargs"]["kwargs"]["prepare_threshold"] is None
    assert captured["kwargs"]["kwargs"]["autocommit"] is False
    assert "row_factory" in captured["kwargs"]["kwargs"]
    assert captured["wait_timeout"] == 10.0
    assert repo._pool is not None


def test_pool_wait_failure_closes_pool_and_redacts_secrets(monkeypatch):
    closed_flags = []

    class _FailingPool:
        check_connection = object()

        def __init__(self, conninfo, **kwargs):
            pass

        def wait(self, timeout=None):
            raise TimeoutError("connection failed for postgresql://nexus_app:LeakSecret99@pgbouncer:6432/nexus")

        def close(self):
            closed_flags.append(True)

    monkeypatch.setattr("src.core.model_persistence.ConnectionPool", _FailingPool)
    with pytest.raises(RuntimeDatabaseIdentityError) as exc_model:
        PostgresModelRepository(
            "postgresql://nexus_app:LeakSecret99@pgbouncer:6432/nexus_telephony",
            enforce_runtime_identity=False,
            use_pool=True,
        )
    assert "LeakSecret99" not in str(exc_model.value)
    assert len(closed_flags) == 1

    monkeypatch.setattr("src.telephony.persistence.ConnectionPool", _FailingPool)
    with pytest.raises(RuntimeDatabaseIdentityError) as exc_tel:
        PostgresTelephonyRepository(
            "postgresql://nexus_app:LeakSecret99@pgbouncer:6432/nexus_telephony",
            enforce_runtime_identity=False,
            use_pool=True,
        )
    assert "LeakSecret99" not in str(exc_tel.value)
    assert len(closed_flags) == 2

    with pytest.raises(DatabaseMigrationError):
        PostgresTelephonyRepository(
            "postgresql://nexus_app:LeakSecret99@pgbouncer:6432/nexus_telephony",
            init_schema=True,
            enforce_runtime_identity=False,
            use_pool=False,
        )


def test_model_repo_closes_pool_on_post_pool_kek_or_crypto_failure(monkeypatch):
    close_calls = []

    class _CountingPool:
        check_connection = object()

        def __init__(self, conninfo, **kwargs):
            pass

        def wait(self, timeout=None):
            pass

        def close(self):
            close_calls.append(True)

    monkeypatch.setattr("src.core.model_persistence.ConnectionPool", _CountingPool)

    # 1. _fetch_db_kek_versions failure closes pool once and preserves original exception
    monkeypatch.setattr(
        PostgresModelRepository,
        "_fetch_db_kek_versions",
        lambda self: (_ for _ in ()).throw(RuntimeError("kek table read failed")),
    )
    with pytest.raises(RuntimeError, match="kek table read failed"):
        PostgresModelRepository(
            "postgresql://nexus_app:SuperSecret99@pgbouncer:6432/nexus_telephony?sslmode=require",
            master_kek=b"0" * 32,
            kms_provider=LocalDevKMSProvider(root_keys_by_version={"dev-kms-v1": b"1" * 32}),
            bootstrap_keks_from_db=True,
            enforce_runtime_identity=False,
            use_pool=True,
        )
    assert len(close_calls) == 1

    # 2. EnvelopeEncryptionEngine failure (missing NEXUS_MASTER_KEK) closes pool once and preserves ValueError
    monkeypatch.delenv("NEXUS_MASTER_KEK", raising=False)
    with pytest.raises(ValueError, match="NEXUS_MASTER_KEK"):
        PostgresModelRepository(
            "postgresql://nexus_app:SuperSecret99@pgbouncer:6432/nexus_telephony?sslmode=require",
            master_kek=None,
            bootstrap_keks_from_db=False,
            enforce_runtime_identity=False,
            use_pool=True,
        )
    assert len(close_calls) == 2

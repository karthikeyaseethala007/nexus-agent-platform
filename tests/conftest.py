"""
Pytest configuration and explicit test-only fixtures for Nexus Agent Platform.
Phase 3A.3.4 Security Architecture.

Security Invariant:
- Runtime code in src/ contains ZERO default database URLs or passwords and fails closed.
- Test defaults in this conftest are strictly scoped to pytest execution and explicitly
  refuse activation if ENVIRONMENT/NEXUS_ENV is production or staging.
- Ephemeral JWT verification keys are generated per test session via CSPRNG.
"""

from __future__ import annotations

import os
import secrets
import sys
import time
import uuid
from collections.abc import Mapping
from typing import Any, Dict, List, Optional

import jwt
import pytest

from src.core.auth import DEFAULT_ALGORITHM, DEFAULT_AUDIENCE, DEFAULT_ISSUER, PrincipalAuthenticator
from src.core.db_config import (
    RuntimeDatabaseIdentityError,
    SCRATCH_MARKER_KEY,
    SCRATCH_MARKER_TABLE,
    SCRATCH_MARKER_VALUE,
    assert_isolated_test_db_url,
    assert_scratch_db_marker_on_connection,
    DESTRUCTIVE_TEST_OPT_IN_ENV,
)
import src.core.schema_migrations as _schema_migrations_mod
from src.core.schema_migrations import apply_schema_migrations

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

try:
    import psycopg_pool
except ImportError:
    psycopg_pool = None  # type: ignore

_DISALLOWED_LIBPQ_CONNECT_KWARGS = frozenset(
    {
        "host",
        "hostaddr",
        "port",
        "dbname",
        "user",
        "password",
        "passfile",
        "service",
        "options",
        "target_session_attrs",
        "sslmode",
        "sslrootcert",
        "sslcert",
        "sslkey",
        "conninfo",
    }
)

# Session-scoped ephemeral signing key (never a static/hardcoded secret)
_EPHEMERAL_TEST_JWT_KEY = secrets.token_hex(32)


def _assert_test_mode_allowed() -> None:
    env = os.environ.get("ENVIRONMENT", "").strip().lower()
    nexus_env = os.environ.get("NEXUS_ENV", "").strip().lower()
    if env in ("production", "prod", "staging") or nexus_env in ("production", "prod", "staging"):
        raise RuntimeError(
            "CRITICAL SECURITY BLOCK: Test database defaults cannot be activated in production/staging."
        )
    if "pytest" not in sys.modules:
        raise RuntimeError(
            "CRITICAL SECURITY BLOCK: Test defaults may only run inside an active pytest session."
        )


def pytest_configure(config: Any) -> None:
    """Sets ephemeral test-only JWT signing key if unset (never sets default DB URLs)."""
    _assert_test_mode_allowed()
    os.environ.setdefault("NEXUS_JWT_SIGNING_KEY", _EPHEMERAL_TEST_JWT_KEY)


def mint_test_principal_token(
    principal_id: str,
    tenant_id: str,
    permissions: List[str],
    roles: Optional[List[str]] = None,
    signing_key: Optional[str | bytes] = None,
    ttl_seconds: float = 300.0,
    issuer: str = DEFAULT_ISSUER,
    audience: str = DEFAULT_AUDIENCE,
    algorithm: str = DEFAULT_ALGORITHM,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    """Test-only helper to mint signed JWT tokens for verifying auth boundary behavior."""
    _assert_test_mode_allowed()
    now = time.time()
    key = signing_key if signing_key is not None else os.environ.get("NEXUS_JWT_SIGNING_KEY", _EPHEMERAL_TEST_JWT_KEY)
    payload: Dict[str, Any] = {
        "sub": principal_id,
        "tenant_id": tenant_id,
        "permissions": permissions,
        "roles": roles or ["operator"],
        "iat": int(now),
        "exp": int(now + ttl_seconds),
        "jti": f"jti-{uuid.uuid4().hex}",
        "iss": issuer,
        "aud": audience,
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, key, algorithm=algorithm)


def _require_guarded_scratch_url(env_var: str) -> str:
    """Validates explicit isolated scratch PostgreSQL prerequisites; skips cleanly if unset."""
    _assert_test_mode_allowed()
    if psycopg is None:
        pytest.skip("psycopg not installed")
    if os.environ.get(DESTRUCTIVE_TEST_OPT_IN_ENV) != "1":
        pytest.skip(f"{DESTRUCTIVE_TEST_OPT_IN_ENV}=1 required for isolated scratch PostgreSQL tests")
    raw_test_url = (os.environ.get("NEXUS_DB_TEST_URL") or "").strip()
    raw_maint_url = (os.environ.get("NEXUS_DB_TEST_MAINT_URL") or "").strip()
    if not raw_test_url or not raw_maint_url:
        pytest.skip("NEXUS_DB_TEST_URL and NEXUS_DB_TEST_MAINT_URL not configured (no default URL fallback)")
    assert_isolated_test_db_url(raw_test_url, label="NEXUS_DB_TEST_URL")
    assert_isolated_test_db_url(raw_maint_url, label="NEXUS_DB_TEST_MAINT_URL")
    raw_target = (os.environ.get(env_var) or "").strip()
    if not raw_target:
        pytest.skip(f"{env_var} not configured for isolated scratch PostgreSQL")
    return assert_isolated_test_db_url(raw_target, label=env_var)


def _scratch_marker_value_from_row(row: Any) -> Any:
    """
    Extracts `marker_value` from a psycopg result row regardless of row factory.

    Supports tuple/list rows (`row[0]`, default `tuple_row`) and mapping rows
    (`dict_row`, returned as `dict`). Returns None for missing/unindexable
    rows so callers fail closed with a marker-mismatch error instead of
    leaking a TypeError/IndexError (D.6.3 REV-B-01).
    """
    if row is None:
        return None
    if isinstance(row, Mapping):
        return row.get("marker_value")
    try:
        return row[0]
    except (TypeError, IndexError, KeyError):
        return None


async def _assert_async_scratch_marker(conn: Any) -> None:
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                f"SELECT marker_value FROM {SCRATCH_MARKER_TABLE} WHERE marker_key = %s",
                (SCRATCH_MARKER_KEY,),
            )
            row = await cur.fetchone()
    except Exception as exc:
        raise RuntimeDatabaseIdentityError(
            f"Target database does not contain required scratch marker table '{SCRATCH_MARKER_TABLE}': {type(exc).__name__}"
        ) from exc
    if not row or str(_scratch_marker_value_from_row(row)) != SCRATCH_MARKER_VALUE:
        raise RuntimeDatabaseIdentityError(
            f"Target database scratch marker mismatch for '{SCRATCH_MARKER_KEY}'."
        )


@pytest.fixture(scope="session", autouse=True)
def enforce_root_pg_isolation_guard():
    """
    Enforces scratch-database opt-in, isolated URL validation, and scratch marker checks
    across all root `tests/` PostgreSQL connections and migration calls.
    """
    _assert_test_mode_allowed()
    if psycopg is None:
        yield
        return

    orig_connect = psycopg.connect
    orig_conn_connect = psycopg.Connection.connect.__func__
    orig_async_conn_connect = psycopg.AsyncConnection.connect.__func__
    orig_pool_connect = psycopg_pool.ConnectionPool._connect if psycopg_pool is not None else None
    orig_async_pool_connect = psycopg_pool.AsyncConnectionPool._connect if psycopg_pool is not None else None
    orig_apply_migrations = _schema_migrations_mod.apply_schema_migrations

    def _validate_guarded_connect_target(conninfo: str = "", kwargs: Optional[Dict[str, Any]] = None) -> str:
        if os.environ.get(DESTRUCTIVE_TEST_OPT_IN_ENV) != "1":
            pytest.skip(f"{DESTRUCTIVE_TEST_OPT_IN_ENV}=1 required before connecting to PostgreSQL")
        raw_test_url = (os.environ.get("NEXUS_DB_TEST_URL") or "").strip()
        raw_maint_url = (os.environ.get("NEXUS_DB_TEST_MAINT_URL") or "").strip()
        if not raw_test_url or not raw_maint_url:
            pytest.skip("NEXUS_DB_TEST_URL and NEXUS_DB_TEST_MAINT_URL required before connecting to PostgreSQL")
        assert_isolated_test_db_url(raw_test_url, label="NEXUS_DB_TEST_URL")
        assert_isolated_test_db_url(raw_maint_url, label="NEXUS_DB_TEST_MAINT_URL")
        for key in (kwargs or {}):
            if str(key).strip().lower() in _DISALLOWED_LIBPQ_CONNECT_KWARGS:
                raise RuntimeDatabaseIdentityError(
                    f"Disallowed PostgreSQL connection override kwarg '{key}' in guarded root test connection"
                )
        return assert_isolated_test_db_url(str(conninfo or ""), label="POSTGRES_CONNECT_URL")

    def _guarded_connect(conninfo: str = "", *args: Any, **kwargs: Any) -> Any:
        validated = _validate_guarded_connect_target(conninfo, kwargs)
        conn = orig_connect(validated, *args, **kwargs)
        try:
            assert_scratch_db_marker_on_connection(conn)
            if not getattr(conn, "autocommit", False):
                conn.rollback()
        except Exception:
            conn.close()
            raise
        return conn

    @classmethod  # type: ignore[misc]
    def _guarded_conn_connect(cls: Any, conninfo: str = "", *args: Any, **kwargs: Any) -> Any:
        validated = _validate_guarded_connect_target(conninfo, kwargs)
        conn = orig_conn_connect(cls, validated, *args, **kwargs)
        try:
            assert_scratch_db_marker_on_connection(conn)
            if not getattr(conn, "autocommit", False):
                conn.rollback()
        except Exception:
            conn.close()
            raise
        return conn

    @classmethod  # type: ignore[misc]
    async def _guarded_async_conn_connect(cls: Any, conninfo: str = "", *args: Any, **kwargs: Any) -> Any:
        validated = _validate_guarded_connect_target(conninfo, kwargs)
        conn = await orig_async_conn_connect(cls, validated, *args, **kwargs)
        try:
            await _assert_async_scratch_marker(conn)
            if not getattr(conn, "autocommit", False):
                await conn.rollback()
        except Exception:
            await conn.close()
            raise
        return conn

    def _guarded_pool_connect(self: Any, *args: Any, **kwargs: Any) -> Any:
        _validate_guarded_connect_target(
            str(getattr(self, "conninfo", "") or ""),
            getattr(self, "kwargs", None) or {},
        )
        assert orig_pool_connect is not None
        return orig_pool_connect(self, *args, **kwargs)

    async def _guarded_async_pool_connect(self: Any, *args: Any, **kwargs: Any) -> Any:
        _validate_guarded_connect_target(
            str(getattr(self, "conninfo", "") or ""),
            getattr(self, "kwargs", None) or {},
        )
        assert orig_async_pool_connect is not None
        return await orig_async_pool_connect(self, *args, **kwargs)

    def _guarded_apply_migrations(migration_url: str) -> None:
        if os.environ.get(DESTRUCTIVE_TEST_OPT_IN_ENV) != "1":
            pytest.skip(f"{DESTRUCTIVE_TEST_OPT_IN_ENV}=1 required before running schema migrations")
        raw_test_url = (os.environ.get("NEXUS_DB_TEST_URL") or "").strip()
        raw_maint_url = (os.environ.get("NEXUS_DB_TEST_MAINT_URL") or "").strip()
        if not raw_test_url or not raw_maint_url:
            pytest.skip("NEXUS_DB_TEST_URL and NEXUS_DB_TEST_MAINT_URL required before running schema migrations")
        assert_isolated_test_db_url(raw_test_url, label="NEXUS_DB_TEST_URL")
        assert_isolated_test_db_url(raw_maint_url, label="NEXUS_DB_TEST_MAINT_URL")
        validated = assert_isolated_test_db_url(migration_url, label="NEXUS_DB_TEST_ADMIN_URL")
        with orig_connect(validated, autocommit=True) as conn:
            assert_scratch_db_marker_on_connection(conn)
        orig_apply_migrations(validated)

    psycopg.connect = _guarded_connect  # type: ignore[assignment]
    psycopg.Connection.connect = _guarded_conn_connect  # type: ignore[method-assign]
    psycopg.AsyncConnection.connect = _guarded_async_conn_connect  # type: ignore[method-assign]
    if psycopg_pool is not None:
        psycopg_pool.ConnectionPool._connect = _guarded_pool_connect  # type: ignore[method-assign]
        psycopg_pool.AsyncConnectionPool._connect = _guarded_async_pool_connect  # type: ignore[method-assign]
    _schema_migrations_mod.apply_schema_migrations = _guarded_apply_migrations  # type: ignore[assignment]
    rebound_modules: List[Any] = []
    for mod in list(sys.modules.values()):
        if mod is not None and getattr(mod, "apply_schema_migrations", None) is orig_apply_migrations:
            setattr(mod, "apply_schema_migrations", _guarded_apply_migrations)
            rebound_modules.append(mod)
    try:
        yield
    finally:
        psycopg.connect = orig_connect  # type: ignore[assignment]
        psycopg.Connection.connect = classmethod(orig_conn_connect)  # type: ignore[method-assign]
        psycopg.AsyncConnection.connect = classmethod(orig_async_conn_connect)  # type: ignore[method-assign]
        if psycopg_pool is not None:
            psycopg_pool.ConnectionPool._connect = orig_pool_connect  # type: ignore[method-assign]
            psycopg_pool.AsyncConnectionPool._connect = orig_async_pool_connect  # type: ignore[method-assign]
        _schema_migrations_mod.apply_schema_migrations = orig_apply_migrations  # type: ignore[assignment]
        for mod in rebound_modules:
            if getattr(mod, "apply_schema_migrations", None) is _guarded_apply_migrations:
                setattr(mod, "apply_schema_migrations", orig_apply_migrations)


@pytest.fixture(scope="session", autouse=True)
def ensure_schema_migrations():
    """Applies schema migrations ONLY when explicit isolated scratch prerequisites are satisfied."""
    _assert_test_mode_allowed()
    if psycopg is None or os.environ.get(DESTRUCTIVE_TEST_OPT_IN_ENV) != "1":
        return
    raw_admin_url = (os.environ.get("NEXUS_DB_TEST_ADMIN_URL") or "").strip()
    raw_test_url = (os.environ.get("NEXUS_DB_TEST_URL") or "").strip()
    raw_maint_url = (os.environ.get("NEXUS_DB_TEST_MAINT_URL") or "").strip()
    if not raw_admin_url or not raw_test_url or not raw_maint_url:
        return
    admin_url = assert_isolated_test_db_url(raw_admin_url, label="NEXUS_DB_TEST_ADMIN_URL")
    assert_isolated_test_db_url(raw_test_url, label="NEXUS_DB_TEST_URL")
    assert_isolated_test_db_url(raw_maint_url, label="NEXUS_DB_TEST_MAINT_URL")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        assert_scratch_db_marker_on_connection(conn)
    _schema_migrations_mod.apply_schema_migrations(admin_url)


@pytest.fixture
def migration_url() -> str:
    return _require_guarded_scratch_url("NEXUS_DB_TEST_ADMIN_URL")


@pytest.fixture
def runtime_url() -> str:
    return _require_guarded_scratch_url("NEXUS_DB_TEST_URL")


@pytest.fixture
def maintenance_url() -> Optional[str]:
    return _require_guarded_scratch_url("NEXUS_DB_TEST_MAINT_URL")


@pytest.fixture
def test_authenticator() -> PrincipalAuthenticator:
    _assert_test_mode_allowed()
    return PrincipalAuthenticator(signing_key=os.environ.get("NEXUS_JWT_SIGNING_KEY", _EPHEMERAL_TEST_JWT_KEY))

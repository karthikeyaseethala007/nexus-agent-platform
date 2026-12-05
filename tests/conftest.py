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
from typing import Any, Dict, List, Optional

import jwt
import pytest

from src.core.auth import DEFAULT_ALGORITHM, DEFAULT_AUDIENCE, DEFAULT_ISSUER, PrincipalAuthenticator
from src.core.db_config import (
    get_maintenance_db_url,
    get_migration_db_url,
    get_runtime_db_url,
)
from src.core.schema_migrations import apply_schema_migrations

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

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
    """Sets test-only loopback PostgreSQL URLs (passwordless local trust instance) if unset."""
    _assert_test_mode_allowed()
    os.environ.setdefault("NEXUS_DB_RUNTIME_URL", "host=127.0.0.1 port=5433 user=nexus_app dbname=nexus_telephony")
    os.environ.setdefault("NEXUS_DB_MIGRATION_URL", "host=127.0.0.1 port=5433 user=nexus_admin dbname=nexus_telephony")
    os.environ.setdefault(
        "NEXUS_DB_MAINTENANCE_URL",
        "host=127.0.0.1 port=5433 user=nexus_maintenance dbname=nexus_telephony",
    )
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


@pytest.fixture(scope="session", autouse=True)
def ensure_schema_migrations():
    """Applies schema migrations, role provisioning, and RLS policies using migration credentials."""
    _assert_test_mode_allowed()
    migration_url = get_migration_db_url()
    try:
        apply_schema_migrations(migration_url)
    except Exception:
        # Integration tests skip cleanly if local PostgreSQL is unavailable
        pass


@pytest.fixture
def migration_url() -> str:
    _assert_test_mode_allowed()
    return get_migration_db_url()


@pytest.fixture
def runtime_url() -> str:
    _assert_test_mode_allowed()
    return get_runtime_db_url()


@pytest.fixture
def maintenance_url() -> Optional[str]:
    _assert_test_mode_allowed()
    return get_maintenance_db_url()


@pytest.fixture
def test_authenticator() -> PrincipalAuthenticator:
    _assert_test_mode_allowed()
    return PrincipalAuthenticator(signing_key=os.environ.get("NEXUS_JWT_SIGNING_KEY", _EPHEMERAL_TEST_JWT_KEY))

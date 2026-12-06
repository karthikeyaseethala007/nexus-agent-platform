"""
Pytest configuration and explicit test-only fixtures for Voice Agent tests.
Phase 3A.3.4 Security Architecture.
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
import time
import uuid
from typing import Any, Dict, List, Optional

import jwt
import pytest

from src.core.auth import DEFAULT_ALGORITHM, DEFAULT_AUDIENCE, DEFAULT_ISSUER
from src.core.db_config import (
    assert_isolated_test_db_url,
    assert_scratch_db_marker_on_connection,
)
from src.core.schema_migrations import apply_schema_migrations, psycopg

logger = logging.getLogger("nexus.tests.conftest")

_EPHEMERAL_VOICE_TEST_JWT_KEY = secrets.token_hex(32)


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
    _assert_test_mode_allowed()
    os.environ.setdefault("NEXUS_JWT_SIGNING_KEY", _EPHEMERAL_VOICE_TEST_JWT_KEY)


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
    key = signing_key if signing_key is not None else os.environ.get("NEXUS_JWT_SIGNING_KEY", _EPHEMERAL_VOICE_TEST_JWT_KEY)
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
def ensure_voice_schema_migrations():
    _assert_test_mode_allowed()
    if psycopg is None:
        logger.info("SKIP_MIGRATIONS: psycopg not installed.")
        return
    raw_admin_url = os.environ.get("NEXUS_DB_TEST_ADMIN_URL", "").strip()
    if not raw_admin_url:
        logger.info("SKIP_MIGRATIONS: NEXUS_DB_TEST_ADMIN_URL not set; skipping session schema migrations.")
        return
    try:
        admin_url = assert_isolated_test_db_url(raw_admin_url, label="NEXUS_DB_TEST_ADMIN_URL")
        with psycopg.connect(admin_url, autocommit=True) as conn:
            assert_scratch_db_marker_on_connection(conn)
        apply_schema_migrations(admin_url)
    except Exception as exc:
        logger.info("SKIP_MIGRATIONS: scratch migration guard/connection refused (%s).", type(exc).__name__)
        return

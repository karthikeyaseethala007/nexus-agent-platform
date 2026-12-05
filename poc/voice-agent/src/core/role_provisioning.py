"""
Out-of-Band Database Role Credential Provisioning, Rotation, and Revocation.
Phase 3A.3.4 Security Implementation.

Decouples role credential lifecycle from schema migration scripts:
- Migrations create roles (nexus_app, nexus_maintenance) without embedded passwords.
- Operators or secret managers invoke this utility out-of-band with credentials injected
  exclusively through protected environment variables or explicit secret-manager parameters.
- Never logs, echoes, or persists plaintext passwords.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Optional

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None  # type: ignore
    sql = None  # type: ignore

from src.core.db_config import DatabaseMigrationError, get_migration_db_url, redact_db_url

logger = logging.getLogger("nexus.role_provisioning")

ALLOWED_PROVISIONED_ROLES = ("nexus_app", "nexus_maintenance")
MIN_PASSWORD_LENGTH = 16


def _validate_role_name(role_name: str) -> str:
    if role_name not in ALLOWED_PROVISIONED_ROLES:
        raise DatabaseMigrationError(
            f"Role '{role_name}' is not an approved application or maintenance role "
            f"(expected one of {ALLOWED_PROVISIONED_ROLES})."
        )
    return role_name


def _validate_password(password: Optional[str], source_name: str) -> str:
    if not password or not password.strip():
        raise DatabaseMigrationError(
            f"Credential provisioning failed closed: '{source_name}' is missing or empty."
        )
    cleaned = password.strip()
    if len(cleaned) < MIN_PASSWORD_LENGTH:
        raise DatabaseMigrationError(
            f"Credential provisioning failed closed: password from '{source_name}' is shorter than "
            f"minimum {MIN_PASSWORD_LENGTH} characters."
        )
    lowered = cleaned.lower()
    if "replace_with_" in lowered or "changeme" in lowered or "<inject_" in lowered:
        raise DatabaseMigrationError(
            f"Credential provisioning failed closed: '{source_name}' contains a placeholder value."
        )
    return cleaned


def provision_role_password(
    migration_url: str,
    role_name: str,
    new_password: Optional[str] = None,
    env_var_name: Optional[str] = None,
) -> None:
    """
    Sets or rotates the login password for an approved least-privilege PostgreSQL role.
    Password must come from a secret manager parameter or protected environment variable.
    """
    if psycopg is None or sql is None:
        raise DatabaseMigrationError("psycopg is required for out-of-band role credential provisioning")

    role = _validate_role_name(role_name)
    source = env_var_name or f"NEXUS_PROVISION_{role_name.upper()}_PASSWORD"
    secret = new_password if new_password is not None else os.environ.get(source)
    validated_pw = _validate_password(secret, source)

    try:
        with psycopg.connect(migration_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, rolsuper, rolcreaterole FROM pg_roles WHERE rolname = current_user;")
                row = cur.fetchone()
                if not row or not (row[1] or row[2]):
                    raise DatabaseMigrationError(
                        f"Role provisioning denied: caller '{row[0] if row else 'unknown'}' lacks CREATEROLE/SUPERUSER authority."
                    )

                stmt = sql.SQL(
                    "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}"
                ).format(sql.Identifier(role), sql.Literal(validated_pw))
                cur.execute(stmt)
        logger.info(
            "AUDIT: Provisioned/rotated credential for role '%s' via migration connection (%s).",
            role,
            redact_db_url(migration_url),
        )
    except DatabaseMigrationError:
        raise
    except Exception as exc:
        redacted = redact_db_url(str(exc))
        logger.error("Failed to provision role '%s': %s", role, redacted)
        raise DatabaseMigrationError(f"Role credential provisioning failed for '{role}': {redacted}") from exc


def revoke_role_credentials(migration_url: str, role_name: str) -> None:
    """
    Emergency revocation / lock-out for an application or maintenance role:
    disables LOGIN and clears the stored password hash (`PASSWORD NULL`).
    """
    if psycopg is None or sql is None:
        raise DatabaseMigrationError("psycopg is required for role credential revocation")

    role = _validate_role_name(role_name)
    try:
        with psycopg.connect(migration_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                stmt = sql.SQL("ALTER ROLE {} WITH NOLOGIN PASSWORD NULL").format(sql.Identifier(role))
                cur.execute(stmt)
        logger.warning("AUDIT: Revoked LOGIN capability and cleared password for role '%s'.", role)
    except Exception as exc:
        redacted = redact_db_url(str(exc))
        raise DatabaseMigrationError(f"Role revocation failed for '{role}': {redacted}") from exc


def provision_all_from_env(migration_url: Optional[str] = None) -> None:
    """Provisions both nexus_app and nexus_maintenance credentials from protected environment variables."""
    target_url = migration_url or get_migration_db_url()
    provision_role_password(
        migration_url=target_url,
        role_name="nexus_app",
        env_var_name="NEXUS_PROVISION_APP_PASSWORD",
    )
    provision_role_password(
        migration_url=target_url,
        role_name="nexus_maintenance",
        env_var_name="NEXUS_PROVISION_MAINT_PASSWORD",
    )


if __name__ == "__main__":
    try:
        provision_all_from_env()
        print("Role credentials provisioned successfully from protected environment.")
    except Exception as e:
        print(f"Role provisioning failed: {redact_db_url(str(e))}", file=sys.stderr)
        sys.exit(1)

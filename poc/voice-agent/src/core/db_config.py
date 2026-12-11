"""
Database Connection Configuration, Credential Separation, and Identity Verification.
Phase 3A.3.4 Security Implementation.

Provides:
- Strict decoupling of Migration, Runtime, and Maintenance connection strings.
- Zero hardcoded database passwords or implicit credential defaults (fail-closed).
- Comprehensive credential redaction for URLs, conninfo, logs, and exceptions.
- Runtime identity assertions ensuring normal application connections authenticate directly as nexus_app.
- Maintenance identity assertions ensuring background sweeps authenticate as nexus_maintenance.
- Fail-closed validation blocking superusers, CREATEROLE, CREATEDB, and BYPASSRLS roles from runtime.
"""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Any, Mapping, Optional, Tuple, Type
from urllib.parse import parse_qs, unquote, urlparse

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore


_FORBIDDEN_PLACEHOLDERS = (
    "replace_with_",
    "<inject_",
    "changeme",
    "your_password",
)


class DatabaseIdentityError(Exception):
    """Base exception for database identity and credential errors."""
    pass


class RuntimeDatabaseIdentityError(DatabaseIdentityError):
    """Raised when runtime database connection fails configuration, least-privilege, or identity assertions."""
    pass


class MaintenanceAuthorizationError(DatabaseIdentityError):
    """Raised when background maintenance operations lack authorized maintenance credentials."""
    pass


class DatabaseMigrationError(DatabaseIdentityError):
    """Raised when database migration operations fail or lack migration credentials."""
    pass


def redact_db_url(conn_str: Optional[str]) -> str:
    """
    Redacts passwords, secrets, and sensitive authentication parameters from database URLs
    and keyword-value conninfo strings for safe logging, __repr__, and error reporting.
    """
    if not conn_str:
        return "<EMPTY_CONNINFO>"

    # 1. Redact URI userinfo passwords: postgresql://user:password@host:port/dbname
    redacted = re.sub(
        r"((?:postgres(?:ql)?(?:\+[a-z0-9_]+)?|mysql|sqlite)://[^:/\s]+:)([^/\s]+)(@[^/\s]+)",
        r"\1***\3",
        conn_str,
        flags=re.IGNORECASE,
    )

    # 2. Redact sensitive query parameters (?password=..., &sslpassword=..., &token=..., etc.)
    redacted = re.sub(
        r"([?&](?:password|sslpassword|passfile|token|secret|api_key)=)([^&\s]+)",
        r"\1***",
        redacted,
        flags=re.IGNORECASE,
    )

    # 3. Redact keyword-value conninfo parameters (quoted or unquoted)
    redacted = re.sub(
        r"(\b(?:password|sslpassword|passfile)\s*=\s*)(?:'[^']*'|\"[^\"]*\"|[^\s]+)",
        r"\1***",
        redacted,
        flags=re.IGNORECASE,
    )

    return redacted


def redact_exception_message(exc: Any) -> str:
    """Sanitizes any exception or error string to prevent credential leakage."""
    return redact_db_url(str(exc))


def _validate_conninfo(
    raw_value: Optional[str],
    env_var: str,
    error_cls: Type[Exception],
) -> str:
    """
    Validates that a configured database connection string is non-empty,
    contains no placeholder tokens, and is syntactically well-formed.
    Fails closed with a redacted error message if invalid.
    """
    if not raw_value or not raw_value.strip():
        raise error_cls(
            f"CRITICAL SECURITY ERROR: {env_var} is not configured. "
            "No implicit fallback or default database credentials are permitted."
        )

    cleaned = raw_value.strip()
    lowered = cleaned.lower()
    for marker in _FORBIDDEN_PLACEHOLDERS:
        if marker in lowered:
            raise error_cls(
                f"CRITICAL SECURITY ERROR: {env_var} contains an unreplaced placeholder value "
                f"({redact_db_url(cleaned)})."
            )

    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", cleaned):
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in ("postgresql", "postgres", "postgresql+psycopg"):
            raise error_cls(
                f"CRITICAL SECURITY ERROR: {env_var} has unsupported URI scheme "
                f"'{parsed.scheme}' ({redact_db_url(cleaned)})."
            )
        dbname = (parsed.path or "").lstrip("/")
        if not parsed.hostname or not parsed.username or not dbname:
            raise error_cls(
                f"CRITICAL SECURITY ERROR: {env_var} must specify username, host, and database name "
                f"({redact_db_url(cleaned)})."
            )
        return cleaned

    # Libpq keyword-value conninfo validation
    has_dbname = bool(re.search(r"\bdbname\s*=\s*\S+", cleaned))
    has_user = bool(re.search(r"\buser\s*=\s*\S+", cleaned))
    has_host = bool(re.search(r"\b(?:host|hostaddr)\s*=\s*\S+", cleaned))
    if not (has_dbname and has_user and has_host):
        raise error_cls(
            f"CRITICAL SECURITY ERROR: {env_var} is malformed; expected valid PostgreSQL URI or "
            f"keyword conninfo containing user, host, and dbname ({redact_db_url(cleaned)})."
        )

    return cleaned


def get_runtime_db_url() -> str:
    """
    Retrieves the dedicated unprivileged application runtime connection string from NEXUS_DB_RUNTIME_URL.
    Fails closed immediately if absent, empty, or invalid. Never falls back to defaults or migration URLs.
    """
    return _validate_conninfo(
        os.environ.get("NEXUS_DB_RUNTIME_URL"),
        env_var="NEXUS_DB_RUNTIME_URL",
        error_cls=RuntimeDatabaseIdentityError,
    )


def get_migration_db_url() -> str:
    """
    Retrieves the dedicated migration connection string from NEXUS_DB_MIGRATION_URL.
    Used strictly for schema deployment, DDL, and migrations. Fails closed if absent or invalid.
    """
    return _validate_conninfo(
        os.environ.get("NEXUS_DB_MIGRATION_URL"),
        env_var="NEXUS_DB_MIGRATION_URL",
        error_cls=DatabaseMigrationError,
    )


def get_maintenance_db_url(required: bool = False) -> Optional[str]:
    """
    Retrieves the dedicated maintenance connection string from NEXUS_DB_MAINTENANCE_URL.
    Returns None when unset unless required=True, in which case it fails closed.
    """
    raw = os.environ.get("NEXUS_DB_MAINTENANCE_URL")
    if not raw or not raw.strip():
        if required:
            raise MaintenanceAuthorizationError(
                "CRITICAL SECURITY ERROR: NEXUS_DB_MAINTENANCE_URL is not configured. "
                "Maintenance operations require dedicated least-privilege credentials."
            )
        return None

    return _validate_conninfo(
        raw,
        env_var="NEXUS_DB_MAINTENANCE_URL",
        error_cls=MaintenanceAuthorizationError,
    )


def verify_runtime_identity(conn: Any) -> None:
    """
    Enforces strict runtime identity assertions on a live database connection.
    Verifies:
    1. session_user == 'nexus_app'
    2. current_user == 'nexus_app'
    3. rolsuper == false (neither superuser nor table owner bypass)
    4. rolbypassrls == false (cannot bypass Row-Level Security)
    5. rolcreaterole == false and rolcreatedb == false (cannot alter roles or databases)

    Fails closed immediately if any assertion is violated.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                current_user,
                session_user,
                COALESCE((SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_super,
                COALESCE((SELECT rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_bypass,
                COALESCE((SELECT rolcreaterole FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_createrole,
                COALESCE((SELECT rolcreatedb FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_createdb
            """
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeDatabaseIdentityError("Failed to query runtime database identity.")

        curr_user = row["current_user"] if isinstance(row, dict) else row[0]
        sess_user = row["session_user"] if isinstance(row, dict) else row[1]
        is_super = row["is_super"] if isinstance(row, dict) else row[2]
        is_bypass = row["is_bypass"] if isinstance(row, dict) else row[3]
        is_createrole = row["is_createrole"] if isinstance(row, dict) else row[4]
        is_createdb = row["is_createdb"] if isinstance(row, dict) else row[5]

        if curr_user != "nexus_app" or sess_user != "nexus_app":
            raise RuntimeDatabaseIdentityError(
                f"CRITICAL SECURITY VIOLATION: Application repository authenticated as "
                f"current_user='{curr_user}', session_user='{sess_user}'. "
                "Normal application runtime must authenticate directly as 'nexus_app'."
            )

        if is_super or is_bypass or is_createrole or is_createdb:
            raise RuntimeDatabaseIdentityError(
                f"CRITICAL SECURITY VIOLATION: Role '{curr_user}' possesses elevated privileges "
                f"(rolsuper={is_super}, rolbypassrls={is_bypass}, "
                f"rolcreaterole={is_createrole}, rolcreatedb={is_createdb}). "
                "Application runtime must have least privilege with zero RLS bypass or DDL capabilities."
            )


def verify_maintenance_identity(conn: Any) -> None:
    """
    Enforces maintenance identity assertions for cross-tenant recovery operations.
    Verifies role is unprivileged (rolsuper=false, rolbypassrls=false, rolcreaterole=false, rolcreatedb=false)
    and is either 'nexus_maintenance' or tenant-scoped 'nexus_app'.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                current_user,
                session_user,
                COALESCE((SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_super,
                COALESCE((SELECT rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_bypass,
                COALESCE((SELECT rolcreaterole FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_createrole,
                COALESCE((SELECT rolcreatedb FROM pg_catalog.pg_roles WHERE rolname = current_user), false) AS is_createdb
            """
        )
        row = cur.fetchone()
        if not row:
            raise MaintenanceAuthorizationError("Failed to query maintenance database identity.")

        curr_user = row["current_user"] if isinstance(row, dict) else row[0]
        sess_user = row["session_user"] if isinstance(row, dict) else row[1]
        is_super = row["is_super"] if isinstance(row, dict) else row[2]
        is_bypass = row["is_bypass"] if isinstance(row, dict) else row[3]
        is_createrole = row["is_createrole"] if isinstance(row, dict) else row[4]
        is_createdb = row["is_createdb"] if isinstance(row, dict) else row[5]

        if curr_user not in ("nexus_maintenance", "nexus_app") or curr_user != sess_user:
            raise MaintenanceAuthorizationError(
                f"CRITICAL SECURITY VIOLATION: Maintenance sweep attempted by unauthorized identity "
                f"current_user='{curr_user}', session_user='{sess_user}'. "
                "Expected direct authentication as 'nexus_maintenance' or tenant-scoped 'nexus_app'."
            )

        if is_super or is_bypass or is_createrole or is_createdb:
            raise MaintenanceAuthorizationError(
                f"CRITICAL SECURITY VIOLATION: Maintenance role '{curr_user}' possesses elevated privileges "
                f"(rolsuper={is_super}, rolbypassrls={is_bypass}, "
                f"rolcreaterole={is_createrole}, rolcreatedb={is_createdb}). "
                "Maintenance workers must be strictly least-privileged."
            )


ISOLATED_TEST_DB_NAME = "nexus_integration_test"
ISOLATED_TEST_DB_PORT = 5433
DESTRUCTIVE_TEST_OPT_IN_ENV = "NEXUS_ALLOW_DESTRUCTIVE_TEST_DB"
SCRATCH_MARKER_TABLE = "nexus_scratch_marker"
SCRATCH_MARKER_KEY = "isolated_integration_test"
SCRATCH_MARKER_VALUE = "NEXUS_EPHEMERAL_SCRATCH_DB"
_BLOCKED_PG_ENV_VARS = ("PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGSERVICE", "PGSERVICEFILE", "PGSYSCONFDIR", "PGPASSFILE", "PGOPTIONS")
_BLOCKED_QUERY_KEYS = frozenset({"host", "hostaddr", "port", "dbname", "service", "passfile"})


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return bool(ip.is_loopback)
    except ValueError:
        return False


def _normalize_host_for_compare(host: str) -> str:
    return "127.0.0.1" if _is_loopback_host(host) else (host or "").strip().lower()


def parse_db_target(conn_str: str, *, label: str = "DB_URL") -> Tuple[str, int, str]:
    """
    Parses a PostgreSQL URI or keyword-value conninfo into (normalized_host, port, dbname)
    without exposing credentials. Rejects multi-host specs and overriding query parameters.
    """
    raw = (conn_str or "").strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        try:
            parsed = urlparse(raw)
        except Exception as exc:
            raise RuntimeDatabaseIdentityError(f"SAFETY ABORT: {label} could not be parsed safely.") from exc
        netloc = parsed.netloc or ""
        hostinfo = netloc.rsplit("@", 1)[-1]
        if "," in hostinfo:
            raise RuntimeDatabaseIdentityError(f"SAFETY ABORT: {label} must not specify multiple hosts.")
        q_keys = {k.strip().lower() for k in parse_qs(parsed.query, keep_blank_values=True).keys()}
        bad_q = sorted(q_keys & _BLOCKED_QUERY_KEYS)
        if bad_q:
            raise RuntimeDatabaseIdentityError(
                f"SAFETY ABORT: {label} contains disallowed query parameter(s): {', '.join(bad_q)}."
            )
        try:
            port = parsed.port or 5432
        except ValueError as exc:
            raise RuntimeDatabaseIdentityError(f"SAFETY ABORT: {label} contains an invalid or multi-host port.") from exc
        host = unquote((parsed.hostname or "").strip()).lower()
        dbname = unquote((parsed.path or "").lstrip("/").strip())
    else:
        for bad_kw in ("hostaddr", "service", "passfile"):
            if re.search(rf"\b{bad_kw}\s*=", raw, re.IGNORECASE):
                raise RuntimeDatabaseIdentityError(f"SAFETY ABORT: {label} contains disallowed parameter '{bad_kw}'.")
        host_matches = re.findall(r"\bhost\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s]+))", raw, re.IGNORECASE)
        port_matches = re.findall(r"\bport\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s]+))", raw, re.IGNORECASE)
        db_matches = re.findall(r"\bdbname\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s]+))", raw, re.IGNORECASE)
        if len(host_matches) > 1 or len(port_matches) > 1 or len(db_matches) > 1:
            raise RuntimeDatabaseIdentityError(f"SAFETY ABORT: {label} must not specify duplicate host/port/dbname.")
        host = (next((g for g in host_matches[0] if g), "") if host_matches else "").strip().lower()
        if "," in host:
            raise RuntimeDatabaseIdentityError(f"SAFETY ABORT: {label} must not specify multiple hosts.")
        port_str = (next((g for g in port_matches[0] if g), "") if port_matches else "").strip()
        port = int(port_str) if port_str.isdigit() else 5432
        dbname = (next((g for g in db_matches[0] if g), "") if db_matches else "").strip()

    return _normalize_host_for_compare(host), port, dbname


def assert_isolated_test_db_url(
    conn_str: str,
    *,
    label: str = "NEXUS_DB_TEST_URL",
    env: Optional[Mapping[str, str]] = None,
    require_destructive_opt_in: bool = True,
) -> str:
    """
    Validates that `conn_str` targets the isolated `nexus_integration_test` database
    on local loopback port 5433, requires NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1 when
    `require_destructive_opt_in=True`, rejects PG* overrides, multi-host URLs, and
    query parameter overrides, and blocks collisions with runtime/maintenance/migration URLs.
    Never includes credentials in errors.
    """
    source_env = env if env is not None else os.environ
    if require_destructive_opt_in and source_env.get(DESTRUCTIVE_TEST_OPT_IN_ENV) != "1":
        raise RuntimeDatabaseIdentityError(
            f"SAFETY ABORT: {DESTRUCTIVE_TEST_OPT_IN_ENV}=1 is required to authorize destructive integration tests."
        )
    active_pg = [v for v in _BLOCKED_PG_ENV_VARS if (source_env.get(v) or "").strip()]
    if active_pg:
        raise RuntimeDatabaseIdentityError(
            f"SAFETY ABORT: Libpq environment override(s) active ({', '.join(active_pg)}); "
            "cannot guarantee isolated test database target."
        )

    validated = _validate_conninfo(conn_str, env_var=label, error_cls=RuntimeDatabaseIdentityError)
    # Inspect raw host before loopback normalization so DNS names / 0.0.0.0 are rejected
    raw_host = ""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", validated):
        raw_host = unquote((urlparse(validated).hostname or "").strip()).lower()
    else:
        hm = re.search(r"\bhost\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s]+))", validated, re.IGNORECASE)
        raw_host = (next((g for g in hm.groups() if g is not None), "") if hm else "").strip().lower()

    host, port, dbname = parse_db_target(validated, label=label)
    if not _is_loopback_host(raw_host) or port != ISOLATED_TEST_DB_PORT or dbname != ISOLATED_TEST_DB_NAME:
        raise RuntimeDatabaseIdentityError(
            f"SAFETY ABORT: {label} must target local loopback port {ISOLATED_TEST_DB_PORT} "
            f"and database '{ISOLATED_TEST_DB_NAME}' (got host='{raw_host or 'unset'}', port={port}, dbname='{dbname or 'unset'}')."
        )

    for protected_var in ("NEXUS_DB_RUNTIME_URL", "NEXUS_DB_MAINTENANCE_URL", "NEXUS_DB_MIGRATION_URL"):
        protected_raw = (source_env.get(protected_var) or "").strip()
        if not protected_raw:
            continue
        p_host, p_port, p_dbname = parse_db_target(protected_raw, label=protected_var)
        if (host, port, dbname) == (p_host, p_port, p_dbname):
            raise RuntimeDatabaseIdentityError(
                f"SAFETY ABORT: {label} targets the same database as {protected_var} "
                f"(host='{host}', port={port}, dbname='{dbname}')."
            )

    return validated


def assert_scratch_db_marker_on_connection(conn: Any) -> None:
    """
    Verifies on an existing database connection that the target database carries
    the explicit ephemeral scratch marker (`nexus_scratch_marker`).
    Fails closed if the marker table or row is absent. Never creates the marker.
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT marker_value FROM {SCRATCH_MARKER_TABLE} "
                "WHERE marker_key = %s LIMIT 1;",
                (SCRATCH_MARKER_KEY,),
            )
            row = cur.fetchone()
    except Exception as exc:
        raise RuntimeDatabaseIdentityError(
            f"SAFETY ABORT: Failed to verify '{SCRATCH_MARKER_TABLE}' on target database connection "
            f"({type(exc).__name__}); refusing destructive test operations."
        ) from exc

    # D.6.3 REV-B-01: support dict_row (Mapping) as well as tuple rows.
    if isinstance(row, Mapping):
        val = row.get("marker_value")
    elif row:
        try:
            val = row[0]
        except (TypeError, IndexError, KeyError):
            val = None
    else:
        val = None
    if val != SCRATCH_MARKER_VALUE:
        raise RuntimeDatabaseIdentityError(
            f"SAFETY ABORT: Target database lacks verified '{SCRATCH_MARKER_TABLE}' row "
            f"('{SCRATCH_MARKER_KEY}'); refusing destructive test operations."
        )


def validate_test_db_url_if_destructive(
    conn_str: str,
    *,
    label: str = "NEXUS_DB_TEST_MAINT_URL",
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[str, bool]:
    """
    When NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1 is active, enforces isolated scratch-DB
    target validation before connecting; otherwise returns (conn_str, False).
    """
    source_env = env if env is not None else os.environ
    if source_env.get(DESTRUCTIVE_TEST_OPT_IN_ENV) == "1":
        return assert_isolated_test_db_url(conn_str, label=label, env=source_env), True
    return conn_str, False

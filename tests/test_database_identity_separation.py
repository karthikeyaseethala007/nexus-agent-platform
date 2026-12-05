"""
Phase 3A.3.4 Database Identity Separation, Fail-Closed Configuration,
Credential-Free Migrations, Out-of-Band Role Provisioning & Least-Privilege Tests.
"""

import os
import secrets
import subprocess
import sys
import pytest

from src.core.db_config import (
    get_runtime_db_url,
    get_migration_db_url,
    get_maintenance_db_url,
    verify_runtime_identity,
    verify_maintenance_identity,
    redact_db_url,
    RuntimeDatabaseIdentityError,
    DatabaseMigrationError,
    MaintenanceAuthorizationError,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.role_provisioning import (
    provision_role_password,
    revoke_role_credentials,
)
from src.core.schema_migrations import MIGRATION_DDL_SQL, apply_schema_migrations
from src.telephony.persistence import PostgresTelephonyRepository

try:
    import psycopg
except ImportError:
    psycopg = None

TEST_MASTER_KEK = b"nexus_test_master_kek_32bytes_k!"


@pytest.mark.unit
def test_credential_redaction_formats():
    """Validates that database passwords and sensitive parameters are redacted across all formats."""
    uri = "postgresql://nexus_app:super_secret_pw123@127.0.0.1:5433/nexus_telephony"
    redacted_uri = redact_db_url(uri)
    assert "super_secret_pw123" not in redacted_uri
    assert "***" in redacted_uri
    assert "nexus_app" in redacted_uri

    # URI with '@' inside password and query params
    uri_at = "postgresql://nexus_app:p@ssw0rd_secret@127.0.0.1:5433/nexus_telephony?sslpassword=tls_secret"
    redacted_at = redact_db_url(uri_at)
    assert "p@ssw0rd_secret" not in redacted_at
    assert "tls_secret" not in redacted_at

    kv_conn = "host=127.0.0.1 port=5433 user=nexus_app password=very_secret_pwd dbname=nexus_telephony"
    redacted_kv = redact_db_url(kv_conn)
    assert "very_secret_pwd" not in redacted_kv
    assert "***" in redacted_kv
    assert "user=nexus_app" in redacted_kv

    quoted_kv = "host=127.0.0.1 port=5433 user=nexus_app password='quoted_secret_value' dbname=nexus_telephony"
    redacted_quoted = redact_db_url(quoted_kv)
    assert "quoted_secret_value" not in redacted_quoted
    assert "***" in redacted_quoted

    assert redact_db_url("") == "<EMPTY_CONNINFO>"
    assert redact_db_url(None) == "<EMPTY_CONNINFO>"


@pytest.mark.unit
def test_missing_and_invalid_credentials_fail_closed(monkeypatch):
    """Proves get_runtime_db_url, get_migration_db_url, and repositories fail closed when env vars are missing/invalid."""
    # 1. Missing runtime URL
    monkeypatch.delenv("NEXUS_DB_RUNTIME_URL", raising=False)
    with pytest.raises(RuntimeDatabaseIdentityError) as exc_rt:
        get_runtime_db_url()
    assert "NEXUS_DB_RUNTIME_URL is not configured" in str(exc_rt.value)

    # 2. Empty runtime URL
    monkeypatch.setenv("NEXUS_DB_RUNTIME_URL", "   ")
    with pytest.raises(RuntimeDatabaseIdentityError):
        get_runtime_db_url()

    # 3. Malformed / placeholder runtime URL with password -> fails closed AND redacts password
    monkeypatch.setenv("NEXUS_DB_RUNTIME_URL", "postgresql://nexus_app:leaked_bad_pw@:5433/")
    with pytest.raises(RuntimeDatabaseIdentityError) as exc_bad:
        get_runtime_db_url()
    assert "leaked_bad_pw" not in str(exc_bad.value)

    monkeypatch.setenv(
        "NEXUS_DB_RUNTIME_URL",
        "postgresql://nexus_app:replace_with_real_secret@db.internal:5432/nexus",
    )
    with pytest.raises(RuntimeDatabaseIdentityError) as exc_placeholder:
        get_runtime_db_url()
    assert "placeholder" in str(exc_placeholder.value).lower()
    assert "replace_with_real_secret" not in str(exc_placeholder.value)

    # 4. Repository constructors fail closed when NEXUS_DB_RUNTIME_URL is missing
    monkeypatch.delenv("NEXUS_DB_RUNTIME_URL", raising=False)
    with pytest.raises(RuntimeDatabaseIdentityError):
        PostgresModelRepository(master_kek=TEST_MASTER_KEK)
    with pytest.raises(RuntimeDatabaseIdentityError):
        PostgresTelephonyRepository()

    # 5. Missing migration URL fails closed
    monkeypatch.delenv("NEXUS_DB_MIGRATION_URL", raising=False)
    with pytest.raises(DatabaseMigrationError):
        get_migration_db_url()

    # 6. Missing maintenance URL returns None when optional, fails closed when required
    monkeypatch.delenv("NEXUS_DB_MAINTENANCE_URL", raising=False)
    assert get_maintenance_db_url(required=False) is None
    with pytest.raises(MaintenanceAuthorizationError):
        get_maintenance_db_url(required=True)


@pytest.mark.unit
def test_outside_pytest_and_production_mode_fail_closed(monkeypatch):
    """Verifies normal runtime processes fail closed without env vars and production mode blocks test defaults."""
    # 1. Subprocess simulating non-test application startup with NEXUS_DB_RUNTIME_URL unset
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("NEXUS_DB_")}
    clean_env["PYTHONPATH"] = "poc/voice-agent:."
    proc = subprocess.run(
        [sys.executable, "-c", "from src.core.db_config import get_runtime_db_url; get_runtime_db_url()"],
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "RuntimeDatabaseIdentityError" in proc.stderr

    # 2. Production guard in tests/conftest.py refuses activation when ENVIRONMENT=production
    from tests.conftest import _assert_test_mode_allowed
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(RuntimeError) as exc_prod:
        _assert_test_mode_allowed()
    assert "cannot be activated in production" in str(exc_prod.value)


@pytest.mark.unit
def test_migration_ddl_contains_no_static_passwords():
    """Verifies schema migration DDL embeds zero literal passwords or reusable role credentials."""
    lowered_ddl = MIGRATION_DDL_SQL.lower()
    assert "password '" not in lowered_ddl
    assert 'password "' not in lowered_ddl
    assert "identified by" not in lowered_ddl
    assert "with login nosuperuser nocreatedb nocreaterole noinherit nobypassrls" in lowered_ddl


@pytest.mark.integration
def test_direct_nexus_app_authentication_and_assertions():
    """Validates that application connection connects directly as nexus_app with zero elevated privileges."""
    if psycopg is None:
        pytest.skip("psycopg not installed")

    runtime_url = get_runtime_db_url()
    with psycopg.connect(runtime_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    current_user,
                    session_user,
                    COALESCE((SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user), false),
                    COALESCE((SELECT rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = current_user), false),
                    COALESCE((SELECT rolcreaterole FROM pg_catalog.pg_roles WHERE rolname = current_user), false),
                    COALESCE((SELECT rolcreatedb FROM pg_catalog.pg_roles WHERE rolname = current_user), false);
                """
            )
            curr_u, sess_u, is_super, is_bypass, is_createrole, is_createdb = cur.fetchone()
            assert curr_u == "nexus_app"
            assert sess_u == "nexus_app"
            assert is_super is False
            assert is_bypass is False
            assert is_createrole is False
            assert is_createdb is False

        verify_runtime_identity(conn)


@pytest.mark.integration
def test_runtime_repositories_reject_migration_superuser_credentials():
    """Fails closed immediately if repositories are initialized with admin credentials or init_schema=True."""
    if psycopg is None:
        pytest.skip("psycopg not installed")

    admin_url = get_migration_db_url()
    with pytest.raises(RuntimeDatabaseIdentityError) as exc_model:
        PostgresModelRepository(admin_url, master_kek=TEST_MASTER_KEK)
    assert "CRITICAL SECURITY VIOLATION" in str(exc_model.value)
    assert "nexus_admin" in str(exc_model.value)

    with pytest.raises(RuntimeDatabaseIdentityError) as exc_tele:
        PostgresTelephonyRepository(admin_url, pool_min_size=1, pool_max_size=2)
    assert "CRITICAL SECURITY VIOLATION" in str(exc_tele.value)
    assert "nexus_admin" in str(exc_tele.value)

    with pytest.raises(DatabaseMigrationError):
        PostgresTelephonyRepository(get_runtime_db_url(), init_schema=True)


@pytest.mark.integration
def test_repository_repr_and_error_redaction():
    """Ensures repository __repr__ and connection failures never disclose credentials."""
    if psycopg is None:
        pytest.skip("psycopg not installed")

    secret_pw = f"ephemeral_{secrets.token_hex(8)}"
    fake_bad_uri = f"postgresql://nexus_app:{secret_pw}@127.0.0.1:59999/nonexistent_db"

    with pytest.raises(RuntimeDatabaseIdentityError) as exc_conn:
        PostgresModelRepository(fake_bad_uri, master_kek=TEST_MASTER_KEK)
    assert secret_pw not in str(exc_conn.value)
    assert "***" in str(exc_conn.value)

    repo = PostgresModelRepository(get_runtime_db_url(), master_kek=TEST_MASTER_KEK)
    assert "nexus_app" in repr(repo)
    assert "password" not in repr(repo).lower() or "***" in repr(repo)


@pytest.mark.integration
def test_nexus_app_ddl_role_creation_and_audit_tampering_blocked():
    """Validates nexus_app cannot create roles, alter privileges, perform DDL, TRUNCATE, or tamper audit logs."""
    if psycopg is None:
        pytest.skip("psycopg not installed")

    runtime_url = get_runtime_db_url()
    with psycopg.connect(runtime_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for stmt in (
                "CREATE TABLE rogue_table (id INT);",
                "DROP TABLE model_tenant_credentials;",
                "ALTER TABLE model_tool_executions ADD COLUMN rogue_col TEXT;",
                "TRUNCATE TABLE model_usage_ledger;",
                "CREATE ROLE rogue_role WITH LOGIN;",
                "ALTER ROLE nexus_app WITH SUPERUSER;",
                "SET ROLE nexus_admin;",
                "SET ROLE nexus_maintenance;",
                "UPDATE nexus_maintenance_audit_log SET status = 'TAMPERED';",
                "DELETE FROM nexus_maintenance_audit_log;",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(stmt)


@pytest.mark.integration
def test_maintenance_role_minimum_privilege_boundaries():
    """
    Validates strict least-privilege boundaries for nexus_maintenance:
    1. Permitted: SELECT/UPDATE on model_tool_executions, SELECT/UPDATE/DELETE on telephony_recipient_locks,
       INSERT/SELECT on nexus_maintenance_audit_log.
    2. Forbidden: INSERT/DELETE on model_tool_executions, UPDATE/DELETE on audit log,
       any access to credential/key/usage/session/webhook/idempotency tables, DDL, or role changes.
    """
    if psycopg is None:
        pytest.skip("psycopg not installed")

    maint_url = get_maintenance_db_url(required=True)
    with psycopg.connect(maint_url, autocommit=True) as conn:
        verify_maintenance_identity(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM model_tool_executions;")
            assert cur.fetchone()[0] >= 0
            cur.execute("SELECT COUNT(*) FROM telephony_recipient_locks;")
            assert cur.fetchone()[0] >= 0
            cur.execute("SELECT COUNT(*) FROM nexus_maintenance_audit_log;")
            assert cur.fetchone()[0] >= 0

            for forbidden_stmt in (
                "SELECT * FROM model_tenant_credentials;",
                "SELECT * FROM telephony_tenant_credentials;",
                "SELECT auth_token_encrypted, api_key_encrypted, api_key FROM telephony_tenant_credentials;",
                "SELECT * FROM model_usage_ledger;",
                "SELECT * FROM telephony_call_sessions;",
                "SELECT * FROM telephony_idempotency_records;",
                "SELECT * FROM telephony_webhook_events;",
                "DELETE FROM model_tool_executions;",
                "INSERT INTO model_tool_executions (tenant_id, tool_execution_id, tool_name, arguments_hash, status, created_at, updated_at, heartbeat_at) VALUES ('t','e','n','h','PENDING',0,0,0);",
                "UPDATE nexus_maintenance_audit_log SET status = 'TAMPERED';",
                "DELETE FROM nexus_maintenance_audit_log;",
                "CREATE TABLE maint_rogue (id INT);",
                "CREATE ROLE maint_rogue_role;",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(forbidden_stmt)


@pytest.mark.integration
def test_disposable_db_migration_and_out_of_band_provisioning_lifecycle():
    """
    Applies credential-free schema migrations to a disposable PostgreSQL database,
    provisions an ephemeral password out-of-band, rotates it, and revokes login access.
    """
    if psycopg is None:
        pytest.skip("psycopg not installed")

    disposable_db = "nexus_disposable_3a34_db"
    admin_postgres_url = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
    try:
        with psycopg.connect(admin_postgres_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS {disposable_db};")
                cur.execute(f"CREATE DATABASE {disposable_db};")
    except Exception as exc:
        pytest.skip(f"Disposable PostgreSQL creation unavailable: {exc}")

    disposable_mig_url = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={disposable_db}"
    try:
        apply_schema_migrations(disposable_mig_url)

        # Out-of-band provisioning fails closed on empty/weak/placeholder passwords
        with pytest.raises(DatabaseMigrationError):
            provision_role_password(disposable_mig_url, "nexus_app", new_password="short")
        with pytest.raises(DatabaseMigrationError):
            provision_role_password(disposable_mig_url, "nexus_app", new_password="replace_with_password_12345")

        # Provision ephemeral random password, verify rolpassword is set (not null)
        pw_v1 = secrets.token_urlsafe(24)
        provision_role_password(disposable_mig_url, "nexus_app", new_password=pw_v1)

        with psycopg.connect(disposable_mig_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT rolcanlogin, rolpassword IS NOT NULL FROM pg_authid WHERE rolname = 'nexus_app';")
                can_login, has_pw = cur.fetchone()
                assert can_login is True
                assert has_pw is True

        # Rotate password
        pw_v2 = secrets.token_urlsafe(24)
        provision_role_password(disposable_mig_url, "nexus_app", new_password=pw_v2)

        # Revoke login & clear password hash, then restore NOLOGIN=False for remaining local trust tests
        revoke_role_credentials(disposable_mig_url, "nexus_app")
        with psycopg.connect(disposable_mig_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT rolcanlogin, rolpassword IS NULL FROM pg_authid WHERE rolname = 'nexus_app';")
                can_login_rev, pw_cleared = cur.fetchone()
                assert can_login_rev is False
                assert pw_cleared is True

        # Re-enable LOGIN (without static password) so shared cluster role stays usable for subsequent local tests
        with psycopg.connect(disposable_mig_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER ROLE nexus_app WITH LOGIN PASSWORD NULL;")
    finally:
        try:
            with psycopg.connect(admin_postgres_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(f"DROP DATABASE IF EXISTS {disposable_db};")
        except Exception:
            pass


@pytest.mark.integration
def test_session_state_sanitization_on_context_exit():
    """Validates that tenant context cleanses session variables via RESET ALL on exit."""
    if psycopg is None:
        pytest.skip("psycopg not installed")

    runtime_url = get_runtime_db_url()
    repo = PostgresModelRepository(runtime_url, master_kek=TEST_MASTER_KEK)
    tenant_id = "tenant_session_cleanse_01"

    with repo.tenant_context(tenant_id) as cur:
        cur.execute("SELECT current_setting('app.current_tenant_id', true);")
        assert cur.fetchone()[0] == tenant_id

    with repo._get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('app.current_tenant_id', true);")
            val = cur.fetchone()[0]
            assert val is None or val == ""


@pytest.mark.integration
def test_maintenance_audit_log_persistence_on_recovery_sweeps():
    """Validates that maintenance sweeps persist structured records in nexus_maintenance_audit_log."""
    if psycopg is None:
        pytest.skip("psycopg not installed")

    runtime_url = get_runtime_db_url()
    repo = PostgresModelRepository(runtime_url, master_kek=TEST_MASTER_KEK)
    tenant_id = "tenant_audit_verify_009"

    repo.recover_stale_executions(stale_timeout_sec=60.0, tenant_id=tenant_id)
    repo.recover_stale_executions(stale_timeout_sec=60.0, tenant_id=None)

    with psycopg.connect(get_migration_db_url()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT service_name, operation, target_tenant_id, status
                FROM nexus_maintenance_audit_log
                ORDER BY audit_id DESC
                LIMIT 5;
                """
            )
            rows = cur.fetchall()
            assert len(rows) >= 2
            operations = [r[1] for r in rows]
            assert "tenant_stale_recovery" in operations
            assert "cross_tenant_stale_recovery" in operations

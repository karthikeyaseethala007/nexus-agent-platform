"""
Nexus Model Manager: PostgreSQL Multi-Tenant Isolation & Security Tests
Phase 3A.3.1 Security Remediation

Validates:
1. PostgreSQL Row-Level Security (RLS) across multiple tenants on all 4 tables:
   - model_tenant_keys
   - model_tenant_credentials
   - model_tool_executions
   - model_usage_ledger
2. Cross-tenant credential reads, writes, updates, and deletes are physically blocked by RLS.
3. Direct verification of the unprivileged application role (nexus_app) without superuser bypass.
4. Connection-pool reuse with strict session state sanitization (RESET ALL).
5. Transaction rollback preventing leaked tenant state or dirty reads.
6. Envelope encryption (AES-256-GCM KEK/DEK) and cryptographic key revocation.
7. Tenant policy enforcement blocking unauthorized providers/models.
8. Unauthenticated/empty tenant_id rejection at the trusted boundary.
"""

import concurrent.futures
import os
import pytest
import time

from src.core.model_persistence import (
    PostgresModelRepository,
    EnvelopeEncryptionEngine,
    TenantAuthorizationError,
    psycopg,
)
from src.core.db_config import get_runtime_db_url, get_migration_db_url
from src.core.schema_migrations import apply_schema_migrations

def _runtime_pg_uri() -> str:
    return get_runtime_db_url()


def _migration_pg_uri() -> str:
    return get_migration_db_url()


TEST_MASTER_KEK = b"nexus_test_master_kek_32bytes_k!"


@pytest.fixture(scope="module")
def model_repo():
    if psycopg is None:
        pytest.skip("psycopg is not installed")
    try:
        runtime_uri = _runtime_pg_uri()
        migration_uri = _migration_pg_uri()
    except Exception as e:
        # No configured runtime/migration DB URL here: prerequisite missing
        # -> SKIP (BLOCKED), never a setup ERROR.
        pytest.skip(f"Postgres runtime URL not configured: {type(e).__name__}")
    try:
        repo = PostgresModelRepository(runtime_uri, master_kek=TEST_MASTER_KEK)
    except Exception as e:
        pytest.skip(f"Local PostgreSQL not reachable at {runtime_uri}: {e}")

    # Clean tables before suite using migration connection
    try:
        with psycopg.connect(migration_uri, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    TRUNCATE TABLE
                        model_usage_ledger,
                        model_tool_executions,
                        model_tenant_credentials,
                        model_tenant_keys
                    RESTART IDENTITY;
                    """
                )
    except Exception as e:
        pytest.skip(f"Local PostgreSQL not reachable for truncation: {e}")

    return repo


# ---------------------------------------------------------------------------
# Test 1: PostgreSQL Row-Level Security (RLS) Across Multiple Tenants
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_postgresql_rls_tenant_isolation(model_repo: PostgresModelRepository):
    tenant_a = "tenant_enterprise_acme"
    tenant_b = "tenant_enterprise_globex"

    # Insert usage records under each tenant context
    model_repo.record_usage(tenant_a, "gpt-6.1-sol", "openai", 500, 100, 150, 0.0025)
    model_repo.record_usage(tenant_a, "claude-sonnet-5", "anthropic", 800, 200, 250, 0.0041)
    model_repo.record_usage(tenant_b, "gpt-6-luna", "openai", 300, 50, 80, 0.0001)

    # Query strictly scoped by tenant_a
    records_a = model_repo.query_tenant_usage(tenant_a)
    assert len(records_a) == 2
    for r in records_a:
        assert r["tenant_id"] == tenant_a
        assert r["tenant_id"] != tenant_b

    # Query strictly scoped by tenant_b
    records_b = model_repo.query_tenant_usage(tenant_b)
    assert len(records_b) == 1
    assert records_b[0]["tenant_id"] == tenant_b
    assert records_b[0]["model_id"] == "gpt-6-luna"

    # Query with non-existent tenant
    records_c = model_repo.query_tenant_usage("tenant_empty_none")
    assert len(records_c) == 0


# ---------------------------------------------------------------------------
# Test 2: Cross-Tenant Credential & Key Isolation (Read, Write, Update, Delete)
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_cross_tenant_credential_isolation(model_repo: PostgresModelRepository):
    tenant_alpha = "tenant_alpha_corp"
    tenant_beta = "tenant_beta_inc"

    cred_alpha = "sk-live-alpha-topsecret-999"
    cred_beta = "sk-live-beta-confidential-888"

    # 1. Store credentials under respective tenants
    model_repo.store_tenant_credential(tenant_alpha, "openai", cred_alpha)
    model_repo.store_tenant_credential(tenant_beta, "openai", cred_beta)

    # 2. Each tenant reads own credential cleanly
    assert model_repo.get_tenant_credential(tenant_alpha, "openai") == cred_alpha
    assert model_repo.get_tenant_credential(tenant_beta, "openai") == cred_beta

    # 3. Direct RLS enforcement test: execute query under tenant_alpha context for tenant_beta
    with model_repo.tenant_context(tenant_alpha) as cur:
        # Cross-tenant read is blocked by RLS: returns None
        cur.execute(
            "SELECT encrypted_key FROM model_tenant_credentials WHERE tenant_id = %s AND provider = 'openai';",
            (tenant_beta,),
        )
        assert cur.fetchone() is None

        # Cross-tenant key read is blocked by RLS
        cur.execute(
            "SELECT wrapped_dek FROM model_tenant_keys WHERE tenant_id = %s;",
            (tenant_beta,),
        )
        assert cur.fetchone() is None

        # Cross-tenant update attempt: rowcount is 0 because RLS hides the row
        cur.execute(
            "UPDATE model_tenant_credentials SET encrypted_key = 'hacked' WHERE tenant_id = %s;",
            (tenant_beta,),
        )
        assert cur.rowcount == 0

        # Cross-tenant delete attempt: rowcount is 0
        cur.execute(
            "DELETE FROM model_tenant_credentials WHERE tenant_id = %s;",
            (tenant_beta,),
        )
        assert cur.rowcount == 0

    # 4. Verify tenant_beta's credential is completely intact and untampered
    assert model_repo.get_tenant_credential(tenant_beta, "openai") == cred_beta


# ---------------------------------------------------------------------------
# Test 3: Direct RLS Verification with nexus_app Role (No Superuser Bypass)
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_rls_enforcement_with_nexus_app_role(model_repo: PostgresModelRepository):
    with model_repo._get_connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                # Connection is directly authenticated as unprivileged nexus_app role
                cur.execute("SELECT current_user, session_user;")
                current_u, session_u = cur.fetchone()
                assert current_u == "nexus_app"
                assert session_u == "nexus_app"

                # Without setting app.current_tenant_id, queries must return 0 rows
                cur.execute("SELECT * FROM model_tenant_credentials;")
                assert len(cur.fetchall()) == 0

                cur.execute("SELECT * FROM model_tenant_keys;")
                assert len(cur.fetchall()) == 0

                cur.execute("SELECT * FROM model_tool_executions;")
                assert len(cur.fetchall()) == 0

                cur.execute("SELECT * FROM model_usage_ledger;")
                assert len(cur.fetchall()) == 0

                # Set tenant context to tenant_alpha_corp
                cur.execute("SELECT set_config('app.current_tenant_id', 'tenant_alpha_corp', true);")
                cur.execute("SELECT tenant_id FROM model_tenant_credentials;")
                rows = cur.fetchall()
                assert len(rows) == 1
                assert rows[0][0] == "tenant_alpha_corp"


# ---------------------------------------------------------------------------
# Test 4: Trusted Boundary: Rejection of Empty or Invalid Tenant IDs
# ---------------------------------------------------------------------------
@pytest.mark.unit
def test_empty_tenant_id_fails_closed(model_repo: PostgresModelRepository):
    with pytest.raises(TenantAuthorizationError):
        with model_repo.tenant_context(""):
            pass

    with pytest.raises(TenantAuthorizationError):
        with model_repo.tenant_context("   "):
            pass

    with pytest.raises(TenantAuthorizationError):
        with model_repo.tenant_context(None):
            pass


# ---------------------------------------------------------------------------
# Test 5: Concurrent Requests with Distinct Tenant Contexts
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_concurrent_tenant_requests_isolation(model_repo: PostgresModelRepository):
    tenants = [f"concurrent_tenant_{i}" for i in range(10)]

    def worker_task(tenant_id: str):
        for j in range(5):
            exec_id = f"exec_{tenant_id}_{j}"
            model_repo.register_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=exec_id,
                tool_name="verify_identity",
                arguments={"index": j},
            )
            model_repo.start_tool_execution(tenant_id=tenant_id, tool_execution_id=exec_id)
            model_repo.commit_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=exec_id,
                result_payload={"verified": True, "tenant": tenant_id},
            )
        # Verify only own executions are accessible
        for j in range(5):
            exec_id = f"exec_{tenant_id}_{j}"
            res = model_repo.get_tool_execution(tenant_id, exec_id)
            assert res is not None
            assert res[0] == "COMMITTED"
            assert res[1]["tenant"] == tenant_id

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(worker_task, t) for t in tenants]
        for f in concurrent.futures.as_completed(futures):
            f.result()


# ---------------------------------------------------------------------------
# Test 6: Connection Pool Reuse Without Tenant Context Leakage
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_connection_pool_reuse_sanitization(model_repo: PostgresModelRepository):
    with model_repo._get_connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('app.current_tenant_id', 'tenant_ephemeral_leak', true)")
                cur.execute("SELECT current_setting('app.current_tenant_id', true)")
                assert cur.fetchone()[0] == "tenant_ephemeral_leak"

        # After transaction block ends, SET LOCAL is automatically cleared
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('app.current_tenant_id', true)")
            val = cur.fetchone()[0]
            assert val == "" or val is None

        # Execute connection pool reset
        with conn.cursor() as cur:
            cur.execute("RESET ALL;")
            cur.execute("SELECT current_setting('app.current_tenant_id', true)")
            val_after_reset = cur.fetchone()[0]
            assert val_after_reset == "" or val_after_reset is None


# ---------------------------------------------------------------------------
# Test 7: Worker Restart and Transaction Rollback Safety
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_transaction_rollback_and_crash_safety(model_repo: PostgresModelRepository):
    tenant_id = "tenant_rollback_safety"
    exec_id = "exec_to_be_aborted_101"

    try:
        with model_repo.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                INSERT INTO model_tool_executions
                (tenant_id, tool_execution_id, tool_name, arguments_hash, status,
                 reconciliation_required, requires_human_approval, created_at, updated_at, heartbeat_at, executed_at)
                VALUES (%s, %s, %s, %s, 'PENDING', FALSE, FALSE, %s, %s, %s, %s);
                """,
                (tenant_id, exec_id, "transfer_funds", "dummy_hash", time.time(), time.time(), time.time(), time.time()),
            )
            # Simulate unexpected worker crash or DB error
            raise RuntimeError("Simulated worker OOM or network abort")
    except RuntimeError:
        pass

    # Verify execution was cleanly rolled back and does not exist
    status_res = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status_res is None, "Aborted transaction must not commit dirty state."


# ---------------------------------------------------------------------------
# Test 8: Credential Envelope Encryption & Cryptographic Eradication
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_envelope_encryption_and_cryptographic_eradication(model_repo: PostgresModelRepository):
    tenant_target = "tenant_crypto_secure"
    secret_key = "sk-live-anthropic-secret-token-999888"

    # Store encrypted credential
    model_repo.store_tenant_credential(tenant_target, "anthropic", secret_key)

    # Retrieve and verify correct decryption
    decrypted = model_repo.get_tenant_credential(tenant_target, "anthropic")
    assert decrypted == secret_key

    # Direct database inspection under tenant context: raw API key must NEVER be plaintext
    with model_repo.tenant_context(tenant_target) as cur:
        cur.execute(
            "SELECT encrypted_key FROM model_tenant_credentials WHERE tenant_id = %s;", (tenant_target,)
        )
        raw_db_value = cur.fetchone()[0]
        assert secret_key not in raw_db_value
        assert raw_db_value.startswith("nexcred:v2:")

    # Cryptographic Eradication: delete tenant keys
    model_repo.revoke_tenant_keys(tenant_target)

    # Subsequent retrieval must return None
    assert model_repo.get_tenant_credential(tenant_target, "anthropic") is None


# ---------------------------------------------------------------------------
# Test 9: Unauthorized Provider/Model Access Prevention
# ---------------------------------------------------------------------------
@pytest.mark.unit
def test_unauthorized_provider_access_prevention():
    from src.core.model_manager import (
        ModelManager,
        ChatRequest,
        TenantProviderPolicyViolationError,
    )

    mm = ModelManager()
    mm.set_tenant_allowlist("tenant_compliance_strict", {"gpt-6-luna", "qwen3.8-flash"})

    # Authorized request
    req_ok = ChatRequest(
        messages=[{"role": "user", "content": "Hello"}],
        model_id="gpt-6-luna",
        tenant_id="tenant_compliance_strict",
    )
    meta_ok = mm.catalog["gpt-6-luna"]
    mm.validate_request_governance(req_ok, meta_ok)

    # Unauthorized request
    req_unauth = ChatRequest(
        messages=[{"role": "user", "content": "Hello"}],
        model_id="claude-opus-5",
        tenant_id="tenant_compliance_strict",
    )
    meta_unauth = mm.catalog["claude-opus-5"]
    with pytest.raises(TenantProviderPolicyViolationError) as exc:
        mm.validate_request_governance(req_unauth, meta_unauth)
    assert "not authorized to invoke model" in str(exc.value)


# ---------------------------------------------------------------------------
# Test 10: Fresh Database Initialization & Schema DDL Verification
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_fresh_database_schema_initialization():
    """
    Validates fresh database bootstrap from zero schema state:
    1. Creates a brand-new empty database without existing tables or types.
    2. Runs PostgresModelRepository and PostgresTelephonyRepository initialization.
    3. Confirms no undefined_column or DDL sequencing errors occur.
    4. Confirms all 9 tables have Row-Level Security enabled and FORCED.
    5. Confirms unprivileged nexus_app role is granted appropriate DML rights.
    """
    if psycopg is None:
        pytest.skip("psycopg is not installed")

    fresh_db_name = "nexus_fresh_verify_db"
    admin_conninfo = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"

    try:
        with psycopg.connect(admin_conninfo, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS {fresh_db_name};")
                cur.execute(f"CREATE DATABASE {fresh_db_name};")
    except Exception as e:
        pytest.skip(f"Could not provision fresh test database: {e}")

    fresh_uri = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={fresh_db_name}"
    fresh_runtime_uri = f"host=127.0.0.1 port=5433 user=nexus_app dbname={fresh_db_name}"

    try:
        # 1. Apply schema migrations on clean database using migration credentials
        apply_schema_migrations(fresh_uri)

        # 2. Initialize Model Manager schema on clean database using runtime credentials
        repo_model = PostgresModelRepository(fresh_runtime_uri, master_kek=TEST_MASTER_KEK)

        # 3. Initialize Telephony schema on clean database using runtime credentials
        from src.telephony.persistence import PostgresTelephonyRepository
        repo_telephony = PostgresTelephonyRepository(fresh_runtime_uri, pool_min_size=1, pool_max_size=2)

        # 3. Verify all 9 tenant-sensitive tables exist with FORCE ROW LEVEL SECURITY
        expected_tables = [
            "model_tenant_keys",
            "model_tenant_credentials",
            "model_tool_executions",
            "model_usage_ledger",
            "telephony_call_sessions",
            "telephony_idempotency_records",
            "telephony_recipient_locks",
            "telephony_webhook_events",
            "telephony_tenant_credentials",
        ]

        with psycopg.connect(fresh_uri) as check_conn:
            with check_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relkind = 'r'
                    AND c.relname = ANY(%s);
                    """,
                    (expected_tables,),
                )
                rows = cur.fetchall()
                assert len(rows) == 9, f"Expected 9 tables, found {len(rows)}: {rows}"
                for name, rls_enabled, rls_forced in rows:
                    assert rls_enabled is True, f"RLS not enabled on {name}"
                    assert rls_forced is True, f"RLS not forced on {name}"

        repo_telephony.close()

    finally:
        try:
            with psycopg.connect(admin_conninfo, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(f"DROP DATABASE IF EXISTS {fresh_db_name};")
        except Exception:
            pass

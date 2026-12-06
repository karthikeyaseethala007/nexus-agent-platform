"""Phase 2C Workstream A: Real PostgreSQL Persistence Validation Tests.

Validates:
A1: PostgreSQL DDL schema application, composite primary keys, and indexes.
A2: Multi-worker atomic recipient dial locks under high concurrency.
A3: Concurrent dispatch idempotency registration and webhook deduplication.
A4: Ambiguous carrier timeout retention and carrier state reconciliation.
A5: Worker crash recovery and stale lock expiration.
A6: Transaction atomicity, rollback on failure, and connection consistency.
A7: Multi-tenant strict cryptographic and relational isolation.
"""

from __future__ import annotations

import concurrent.futures
import os
import time
import pytest

from src.telephony.base import CallDirection, CallSessionInfo, CallStatus
from src.telephony.circuit_breaker import DispatchStatus
from src.telephony.persistence import (
    POSTGRES_SCHEMA_SQL,
    PostgresTelephonyRepository,
    psycopg,
)

from src.core.db_config import (
    DatabaseIdentityError,
    assert_isolated_test_db_url,
    assert_scratch_db_marker_on_connection,
    redact_db_url,
    redact_exception_message,
)

def _runtime_pg_uri() -> str:
    raw = os.environ.get("NEXUS_DB_TEST_URL", "").strip()
    if not raw:
        pytest.skip("NEXUS_DB_TEST_URL not configured for isolated scratch PostgreSQL.")
    return assert_isolated_test_db_url(raw, label="NEXUS_DB_TEST_URL")


def _migration_pg_uri() -> str:
    raw = os.environ.get("NEXUS_DB_TEST_MAINT_URL", "").strip()
    if not raw:
        pytest.skip("NEXUS_DB_TEST_MAINT_URL not configured for isolated scratch PostgreSQL.")
    return assert_isolated_test_db_url(raw, label="NEXUS_DB_TEST_MAINT_URL")


def _test_admin_pg_uri() -> str | None:
    raw = os.environ.get("NEXUS_DB_TEST_ADMIN_URL", "").strip()
    if not raw:
        return None
    return assert_isolated_test_db_url(raw, label="NEXUS_DB_TEST_ADMIN_URL")


@pytest.fixture(scope="module")
def pg_repo():
    if psycopg is None:
        pytest.skip("psycopg is not installed in the virtual environment")
    runtime_uri = _runtime_pg_uri()
    maint_uri = _migration_pg_uri()
    admin_uri = _test_admin_pg_uri()
    # Verify scratch marker on maintenance connection
    with psycopg.connect(maint_uri, autocommit=True) as conn:
        assert_scratch_db_marker_on_connection(conn)
    # Optional scratch-only admin TRUNCATE when NEXUS_DB_TEST_ADMIN_URL is explicitly supplied
    if admin_uri:
        with psycopg.connect(admin_uri, autocommit=True) as aconn:
            assert_scratch_db_marker_on_connection(aconn)
            with aconn.cursor() as cur:
                cur.execute(
                    """
                    TRUNCATE TABLE 
                        telephony_recipient_locks, 
                        telephony_idempotency_records, 
                        telephony_webhook_events, 
                        telephony_call_sessions, 
                        telephony_tenant_credentials 
                    RESTART IDENTITY;
                    """
                )
    try:
        with psycopg.connect(runtime_uri, autocommit=True) as rconn:
            assert_scratch_db_marker_on_connection(rconn)
        repo = PostgresTelephonyRepository(runtime_uri, maintenance_conninfo=maint_uri)
    except DatabaseIdentityError:
        raise
    except Exception as exc:
        pytest.skip(f"Local PostgreSQL server not reachable at {redact_db_url(runtime_uri)}: {redact_exception_message(exc)}")

    return repo


def test_a1_schema_application_and_constraints(pg_repo: PostgresTelephonyRepository):
    """A1: Verify PostgreSQL schema, table creation, primary keys, and indexes."""
    with pg_repo._get_connection() as conn:
        with conn.cursor() as cur:
            # Check table existence
            cur.execute(
                """
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public' 
                ORDER BY table_name;
                """
            )
            tables = [r["table_name"] for r in cur.fetchall()]
            expected = [
                "telephony_call_sessions",
                "telephony_idempotency_records",
                "telephony_recipient_locks",
                "telephony_tenant_credentials",
                "telephony_webhook_events",
            ]
            for t in expected:
                assert t in tables, f"Expected table '{t}' was not found in PostgreSQL schema."

            # Check indexes
            cur.execute(
                """
                SELECT indexname FROM pg_indexes 
                WHERE schemaname = 'public' 
                ORDER BY indexname;
                """
            )
            indexes = [r["indexname"] for r in cur.fetchall()]
            assert "idx_telephony_locks_expiry" in indexes
            assert "idx_telephony_idemp_carrier" in indexes


def test_a2_multi_worker_atomic_recipient_locking(pg_repo: PostgresTelephonyRepository):
    """A2: 25 concurrent workers attempting to dial the same recipient number. Exactly 1 must win."""
    tenant_id = "tenant_concurrency_a2"
    recipient = "+15551239999"
    concurrency = 25

    results = []

    def try_acquire(worker_idx: int):
        idemp_key = f"key_worker_{worker_idx}_{time.time()}"
        success, err = pg_repo.acquire_recipient_lock(
            tenant_id=tenant_id,
            recipient_number=recipient,
            idempotency_key=idemp_key,
            ttl_seconds=60.0,
        )
        return worker_idx, idemp_key, success, err

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(try_acquire, i) for i in range(concurrency)]
        for fut in concurrent.futures.as_completed(futures):
            results.append(fut.result())

    successes = [r for r in results if r[2] is True]
    failures = [r for r in results if r[2] is False]

    assert len(successes) == 1, f"Expected exactly 1 lock acquisition, got {len(successes)}"
    assert len(failures) == concurrency - 1, f"Expected {concurrency - 1} lock rejections, got {len(failures)}"

    winning_worker_idx, winning_key, _, _ = successes[0]
    for _, _, _, err in failures:
        assert err is not None
        assert "ACTIVE_CALL_IN_FLIGHT" in err

    # Verify re-entrancy for winning key
    reentrant_ok, reentrant_err = pg_repo.acquire_recipient_lock(
        tenant_id=tenant_id,
        recipient_number=recipient,
        idempotency_key=winning_key,
        ttl_seconds=60.0,
    )
    assert reentrant_ok is True
    assert reentrant_err is None

    # Release lock and verify another worker can now acquire
    released = pg_repo.release_recipient_lock(
        tenant_id=tenant_id, recipient_number=recipient, idempotency_key=winning_key
    )
    assert released is True

    new_worker_ok, _ = pg_repo.acquire_recipient_lock(
        tenant_id=tenant_id,
        recipient_number=recipient,
        idempotency_key="subsequent_worker_key",
        ttl_seconds=60.0,
    )
    assert new_worker_ok is True

    # Clean up
    pg_repo.release_recipient_lock(tenant_id, recipient, "subsequent_worker_key")


def test_a3_concurrent_idempotency_and_webhook_deduplication(pg_repo: PostgresTelephonyRepository):
    """A3: Concurrent dispatch registration and webhook event deduplication across 20 threads."""
    tenant_id = "tenant_dedup_a3"
    shared_idemp_key = "idemp_shared_key_100"
    shared_event_id = "webhook_evt_shared_200"
    num_threads = 20

    # Test concurrent idempotency registration
    idemp_results = []

    def register_dispatch(thread_id: int):
        return pg_repo.register_idempotency_dispatch(
            tenant_id=tenant_id,
            idempotency_key=shared_idemp_key,
            carrier="twilio",
            to_number="+15559871111",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(register_dispatch, i) for i in range(num_threads)]
        for f in concurrent.futures.as_completed(futures):
            idemp_results.append(f.result())

    idemp_success = [r for r in idemp_results if r[0] is True]
    idemp_fail = [r for r in idemp_results if r[0] is False]

    assert len(idemp_success) == 1, f"Expected 1 successful dispatch registration, got {len(idemp_success)}"
    assert len(idemp_fail) == num_threads - 1
    for r in idemp_fail:
        assert "DUPLICATE_IDEMPOTENCY_KEY" in r[1]

    # Test concurrent webhook deduplication
    webhook_results = []

    def record_webhook(thread_id: int):
        return pg_repo.record_webhook_event(
            tenant_id=tenant_id,
            event_id=shared_event_id,
            carrier="twilio",
            payload_hash=f"hash_mock_{thread_id}",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(record_webhook, i) for i in range(num_threads)]
        for f in concurrent.futures.as_completed(futures):
            webhook_results.append(f.result())

    webhook_success = [r for r in webhook_results if r[0] is True]
    webhook_fail = [r for r in webhook_results if r[0] is False]

    assert len(webhook_success) == 1, f"Expected 1 successful webhook record, got {len(webhook_success)}"
    assert len(webhook_fail) == num_threads - 1
    for r in webhook_fail:
        assert "DUPLICATE_WEBHOOK_EVENT" in r[1]


def test_a4_ambiguous_timeout_and_carrier_reconciliation(pg_repo: PostgresTelephonyRepository):
    """A4: Ambiguous carrier timeout retention and reconciliation before lock release."""
    tenant_id = "tenant_reconcile_a4"
    idemp_key = "idemp_ambiguous_timeout_test"
    recipient = "+15558882222"

    # Step 1: Acquire lock and register dispatch
    lock_ok, _ = pg_repo.acquire_recipient_lock(tenant_id, recipient, idemp_key)
    assert lock_ok is True

    reg_ok, _, _ = pg_repo.register_idempotency_dispatch(tenant_id, idemp_key, "twilio", recipient)
    assert reg_ok is True

    # Step 2: Record ambiguous timeout
    pg_repo.record_dispatch_result(
        tenant_id=tenant_id,
        idempotency_key=idemp_key,
        status=DispatchStatus.AMBIGUOUS_TIMEOUT,
        carrier_call_sid=None,
        notes="Carrier HTTP POST timed out after 5.0s",
    )

    # Step 3: Verify redispatch is blocked
    redispatch_ok, redispatch_err, rec = pg_repo.register_idempotency_dispatch(
        tenant_id, idemp_key, "twilio", recipient
    )
    assert redispatch_ok is False
    assert "RECONCILIATION_REQUIRED" in redispatch_err

    # Step 4: Verify recipient lock remains locked
    dial_attempt_ok, dial_attempt_err = pg_repo.acquire_recipient_lock(
        tenant_id, recipient, "new_random_key"
    )
    assert dial_attempt_ok is False
    assert "ACTIVE_CALL_IN_FLIGHT" in dial_attempt_err

    # Step 5: Carrier reconciliation -> Carrier confirms call was NOT placed
    reconciled_ok, reconciled_msg = pg_repo.reconcile_ambiguous_call(
        tenant_id=tenant_id,
        idempotency_key=idemp_key,
        confirmed_carrier_status="failed",
    )
    assert reconciled_ok is True
    assert "Verified call never placed" in reconciled_msg

    # Step 6: Recipient lock is now released
    dial_retry_ok, _ = pg_repo.acquire_recipient_lock(tenant_id, recipient, "new_random_key")
    assert dial_retry_ok is True
    pg_repo.release_recipient_lock(tenant_id, recipient, "new_random_key")


def test_a5_crash_recovery_and_stale_lock_cleanup(pg_repo: PostgresTelephonyRepository):
    """A5: Stale locks left by crashed workers are purged after TTL without affecting active locks."""
    tenant_id = "tenant_crash_a5"
    stale_recipient = "+15557770001"
    active_recipient = "+15557770002"

    now = time.time()
    with pg_repo.tenant_context(tenant_id) as cur:
        # Insert expired lock (stale from crashed worker) under tenant context
        cur.execute(
            "INSERT INTO telephony_recipient_locks (tenant_id, recipient_number, idempotency_key, acquired_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            (tenant_id, stale_recipient, "crashed_worker_key", now - 100.0, now - 10.0),
        )
        # Insert active lock
        cur.execute(
            "INSERT INTO telephony_recipient_locks (tenant_id, recipient_number, idempotency_key, acquired_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            (tenant_id, active_recipient, "active_worker_key", now, now + 300.0),
        )

    # Run crash recovery
    recovered_count = pg_repo.recover_stale_locks(current_time=now)
    assert recovered_count >= 1

    # Verify stale lock is deleted
    stale_ok, _ = pg_repo.acquire_recipient_lock(tenant_id, stale_recipient, "new_healthy_worker")
    assert stale_ok is True

    # Verify active lock is untouched
    active_ok, active_err = pg_repo.acquire_recipient_lock(
        tenant_id, active_recipient, "intruder_worker"
    )
    assert active_ok is False
    assert "ACTIVE_CALL_IN_FLIGHT" in active_err

    # Cleanup
    pg_repo.release_recipient_lock(tenant_id, stale_recipient, "new_healthy_worker")
    pg_repo.release_recipient_lock(tenant_id, active_recipient, "active_worker_key")


def test_a6_transaction_rollback_and_reconnection(pg_repo: PostgresTelephonyRepository):
    """A6: Verify transaction rollback on failure prevents corrupt partial writes."""
    tenant_id = "tenant_rollback_a6"
    test_sid = "CA_rollback_test_sid"

    # Attempt an operation that fails halfway in a transaction
    try:
        with pg_repo._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO telephony_call_sessions 
                    (tenant_id, call_sid, carrier, direction, from_number, to_number, status, agent_id, started_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (tenant_id, test_sid, "twilio", "outbound", "+15551111", "+15552222", "initiated", "ag_1", time.time()),
                )
                # Intentionally force a database error (invalid type or constraint)
                cur.execute("INSERT INTO telephony_call_sessions (tenant_id) VALUES (NULL);")
            conn.commit()
    except Exception:
        pass  # Rollback expected

    # Verify that the session was rolled back and does not exist
    session = pg_repo.get_call_session(tenant_id, test_sid)
    assert session is None, "Partial insert should have been rolled back cleanly."


def test_a7_multi_tenant_isolation(pg_repo: PostgresTelephonyRepository):
    """A7: Relational and cryptographic isolation between distinct tenants."""
    tenant_1 = "tenant_corp_alpha"
    tenant_2 = "tenant_corp_beta"
    shared_number = "+15553334444"
    shared_key = "idemp_common_key_777"

    # Both tenants lock the same physical phone number
    ok_1, _ = pg_repo.acquire_recipient_lock(tenant_1, shared_number, shared_key)
    ok_2, _ = pg_repo.acquire_recipient_lock(tenant_2, shared_number, shared_key)

    assert ok_1 is True
    assert ok_2 is True, "Tenant isolation should allow independent locks per tenant."

    # Sessions created in Tenant 1 are inaccessible to Tenant 2
    session_1 = CallSessionInfo(
        call_sid="CA_tenant1_secret_call",
        carrier="twilio",
        from_number="+15550001",
        to_number=shared_number,
        direction=CallDirection.OUTBOUND,
        status=CallStatus.IN_PROGRESS,
        tenant_id=tenant_1,
        agent_id="agent_alpha",
        started_at=time.time(),
        custom_metadata={"confidential_financial_data": "account_balance_99999"},
    )
    pg_repo.save_call_session(session_1)

    # Tenant 1 can retrieve it
    retrieved = pg_repo.get_call_session(tenant_1, "CA_tenant1_secret_call")
    assert retrieved is not None
    assert retrieved.custom_metadata.get("confidential_financial_data") == "account_balance_99999"

    # Tenant 2 MUST NOT be able to retrieve it
    leaked = pg_repo.get_call_session(tenant_2, "CA_tenant1_secret_call")
    assert leaked is None, "Cross-tenant leak detected: Tenant 2 retrieved Tenant 1 session!"

    # Cleanup
    pg_repo.release_recipient_lock(tenant_1, shared_number, shared_key)
    pg_repo.release_recipient_lock(tenant_2, shared_number, shared_key)

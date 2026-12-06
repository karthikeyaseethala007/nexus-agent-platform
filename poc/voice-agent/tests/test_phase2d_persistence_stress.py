"""Phase 2D Workstream E: Multi-Process Persistence Stress & Correctness Tests.

Validates durable database transactions, atomic locks, and idempotency guarantees under
real multi-process OS concurrency, process crashes, ambiguous timeouts, and pool exhaustion:
E1: Multi-process atomic recipient locking race (10 processes, exactly 1 winner).
E2: Multi-process concurrent idempotency registration race (10 processes, exactly 1 winner).
E3: Multi-process concurrent webhook event delivery race (10 processes, exactly 1 winner).
E4: Dual-tenant identical recipient number concurrency (complete isolation).
E5: Worker crash simulation & stale-lock reclamation.
E6: Ambiguous timeout persistence across restarts and carrier reconciliation.
E7: Connection pool exhaustion under burst load with graceful timeout and recovery.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import time
import pytest

from src.telephony.circuit_breaker import DispatchStatus
from src.telephony.persistence import PostgresTelephonyRepository, psycopg

try:
    from psycopg_pool import PoolTimeout
except ImportError:
    PoolTimeout = Exception

from src.core.db_config import (
    DatabaseIdentityError,
    assert_isolated_test_db_url,
    assert_scratch_db_marker_on_connection,
    redact_exception_message,
)

def _runtime_pg_uri() -> str:
    raw = os.environ.get("NEXUS_DB_TEST_URL", "").strip()
    if not raw:
        pytest.skip("NEXUS_DB_TEST_URL not configured for isolated scratch PostgreSQL.")
    return assert_isolated_test_db_url(raw, label="NEXUS_DB_TEST_URL")


def _verified_scratch_uri(uri: str | None = None, label: str = "NEXUS_DB_TEST_URL") -> str:
    target = assert_isolated_test_db_url(uri if uri is not None else _runtime_pg_uri(), label=label)
    with psycopg.connect(target, autocommit=True) as conn:
        assert_scratch_db_marker_on_connection(conn)
    return target


def _maint_pg_uri() -> str:
    raw = os.environ.get("NEXUS_DB_TEST_MAINT_URL", "").strip()
    if not raw:
        pytest.skip("NEXUS_DB_TEST_MAINT_URL not configured for isolated scratch PostgreSQL.")
    return _verified_scratch_uri(raw, label="NEXUS_DB_TEST_MAINT_URL")


# Top-level helper functions for multi-process execution (must be pickleable)
def _proc_acquire_lock(uri: str, tenant_id: str, recipient: str, idemp_key: str, barrier: Any, out_q: Any):
    try:
        verified = _verified_scratch_uri(uri)
        repo = PostgresTelephonyRepository(verified, pool_min_size=1, pool_max_size=3, init_schema=False)
        barrier.wait(timeout=5.0)  # Synchronize launch across all processes
        ok, err = repo.acquire_recipient_lock(tenant_id, recipient, idemp_key, ttl_seconds=60.0)
        repo.close()
        out_q.put((ok, err))
    except Exception as e:
        out_q.put((False, f"PROC_EXCEPTION: {redact_exception_message(e)}"))


def _proc_register_idemp(uri: str, tenant_id: str, idemp_key: str, to_number: str, barrier: Any, out_q: Any):
    try:
        verified = _verified_scratch_uri(uri)
        repo = PostgresTelephonyRepository(verified, pool_min_size=1, pool_max_size=3, init_schema=False)
        barrier.wait(timeout=5.0)
        ok, err, existing = repo.register_idempotency_dispatch(tenant_id, idemp_key, "twilio", to_number)
        repo.close()
        out_q.put((ok, err))
    except Exception as e:
        out_q.put((False, f"PROC_EXCEPTION: {redact_exception_message(e)}"))


def _proc_record_webhook(uri: str, tenant_id: str, event_id: str, payload_hash: str, barrier: Any, out_q: Any):
    try:
        verified = _verified_scratch_uri(uri)
        repo = PostgresTelephonyRepository(verified, pool_min_size=1, pool_max_size=3, init_schema=False)
        barrier.wait(timeout=5.0)
        ok, err = repo.record_webhook_event(tenant_id, event_id, "twilio", payload_hash)
        repo.close()
        out_q.put((ok, err))
    except Exception as e:
        out_q.put((False, f"PROC_EXCEPTION: {redact_exception_message(e)}"))


def _proc_hold_lock_and_die(uri: str, tenant_id: str, recipient: str, idemp_key: str, pipe_conn: Any):
    try:
        verified = _verified_scratch_uri(uri)
        repo = PostgresTelephonyRepository(verified, pool_min_size=1, pool_max_size=2, init_schema=False)
        ok, err = repo.acquire_recipient_lock(tenant_id, recipient, idemp_key, ttl_seconds=1.0)
        pipe_conn.send((ok, err))
        pipe_conn.close()
        # Process halts immediately without closing or releasing lock (simulating SIGKILL)
        os._exit(0)
    except Exception as e:
        pipe_conn.send((False, redact_exception_message(e)))
        pipe_conn.close()
        os._exit(1)


@pytest.fixture
def pg_repo():
    if psycopg is None:
        pytest.skip("psycopg is not installed")
    uri = _runtime_pg_uri()
    maint_uri = _maint_pg_uri()
    try:
        # Verify scratch marker on a raw connection BEFORE PostgresTelephonyRepository runs init_schema
        with psycopg.connect(uri, autocommit=True) as conn:
            assert_scratch_db_marker_on_connection(conn)
        repo = PostgresTelephonyRepository(uri, pool_min_size=2, pool_max_size=10, maintenance_conninfo=maint_uri)
        yield repo
        repo.close()
    except DatabaseIdentityError:
        raise
    except Exception as e:
        pytest.skip(f"PostgreSQL test database unavailable: {redact_exception_message(e)}")


def test_e1_multiprocess_atomic_recipient_locking(pg_repo: PostgresTelephonyRepository):
    """E1: 10 independent OS processes race to lock the same recipient number. Exactly 1 must win."""
    ctx = mp.get_context("spawn")
    tenant_id = f"tenant_stress_e1_{time.time_ns()}"
    recipient = "+15558880001"
    num_procs = 10
    runtime_uri = _runtime_pg_uri()

    barrier = ctx.Barrier(num_procs)
    out_q = ctx.Queue()
    procs = []

    for i in range(num_procs):
        idemp_key = f"key_proc_{i}_{time.time_ns()}"
        p = ctx.Process(
            target=_proc_acquire_lock,
            args=(runtime_uri, tenant_id, recipient, idemp_key, barrier, out_q),
        )
        p.start()
        procs.append(p)

    for p in procs:
        p.join(timeout=10.0)

    results = []
    while not out_q.empty():
        results.append(out_q.get_nowait())

    assert len(results) == num_procs
    successes = [r for r in results if r[0] is True]
    failures = [r for r in results if r[0] is False]

    assert len(successes) == 1, f"Expected exactly 1 winner, got {len(successes)}"
    assert len(failures) == num_procs - 1
    for f in failures:
        assert "ACTIVE_CALL_IN_FLIGHT" in f[1]


def test_e2_multiprocess_concurrent_idempotency_dispatch(pg_repo: PostgresTelephonyRepository):
    """E2: 10 independent OS processes race to register the same idempotency key. Exactly 1 must win."""
    ctx = mp.get_context("spawn")
    tenant_id = f"tenant_stress_e2_{time.time_ns()}"
    shared_key = f"idemp_shared_{time.time_ns()}"
    to_number = "+15558880002"
    num_procs = 10
    runtime_uri = _runtime_pg_uri()

    barrier = ctx.Barrier(num_procs)
    out_q = ctx.Queue()
    procs = []

    for i in range(num_procs):
        p = ctx.Process(
            target=_proc_register_idemp,
            args=(runtime_uri, tenant_id, shared_key, to_number, barrier, out_q),
        )
        p.start()
        procs.append(p)

    for p in procs:
        p.join(timeout=10.0)

    results = []
    while not out_q.empty():
        results.append(out_q.get_nowait())

    assert len(results) == num_procs
    successes = [r for r in results if r[0] is True]
    failures = [r for r in results if r[0] is False]

    assert len(successes) == 1, f"Expected exactly 1 winner, got {len(successes)}"
    assert len(failures) == num_procs - 1
    for f in failures:
        assert "DUPLICATE_IDEMPOTENCY_KEY" in f[1]


def test_e3_multiprocess_concurrent_webhook_delivery(pg_repo: PostgresTelephonyRepository):
    """E3: 10 independent OS processes simulate duplicate carrier webhooks arriving concurrently. Exactly 1 must win."""
    ctx = mp.get_context("spawn")
    tenant_id = f"tenant_stress_e3_{time.time_ns()}"
    shared_event_id = f"evt_shared_{time.time_ns()}"
    payload_hash = "sha256_dummy_webhook_payload_hash"
    num_procs = 10
    runtime_uri = _runtime_pg_uri()

    barrier = ctx.Barrier(num_procs)
    out_q = ctx.Queue()
    procs = []

    for i in range(num_procs):
        p = ctx.Process(
            target=_proc_record_webhook,
            args=(runtime_uri, tenant_id, shared_event_id, payload_hash, barrier, out_q),
        )
        p.start()
        procs.append(p)

    for p in procs:
        p.join(timeout=10.0)

    results = []
    while not out_q.empty():
        results.append(out_q.get_nowait())

    assert len(results) == num_procs
    successes = [r for r in results if r[0] is True]
    failures = [r for r in results if r[0] is False]

    assert len(successes) == 1, f"Expected exactly 1 winner, got {len(successes)}"
    assert len(failures) == num_procs - 1
    for f in failures:
        assert "DUPLICATE_WEBHOOK_EVENT" in f[1]


def test_e4_dual_tenant_identical_recipient_concurrency(pg_repo: PostgresTelephonyRepository):
    """E4: Two distinct tenants simultaneously dial the identical phone number. Both must succeed."""
    tenant_a = f"tenant_alpha_{time.time_ns()}"
    tenant_b = f"tenant_beta_{time.time_ns()}"
    shared_recipient = "+15559990001"
    key_a = f"key_a_{time.time_ns()}"
    key_b = f"key_b_{time.time_ns()}"

    ok_a, err_a = pg_repo.acquire_recipient_lock(tenant_a, shared_recipient, key_a)
    ok_b, err_b = pg_repo.acquire_recipient_lock(tenant_b, shared_recipient, key_b)

    assert ok_a is True, f"Tenant A failed: {err_a}"
    assert ok_b is True, f"Tenant B failed: {err_b}"

    # Verify each tenant holds their respective lock
    released_a = pg_repo.release_recipient_lock(tenant_a, shared_recipient, key_a)
    released_b = pg_repo.release_recipient_lock(tenant_b, shared_recipient, key_b)

    assert released_a is True
    assert released_b is True


def test_e5_worker_crash_and_stale_lock_recovery(pg_repo: PostgresTelephonyRepository):
    """E5: Worker process acquires lock with short TTL and abruptly terminates; stale lock is reclaimed."""
    ctx = mp.get_context("spawn")
    tenant_id = f"tenant_crash_e5_{time.time_ns()}"
    recipient = "+15557770001"
    crashed_key = f"crashed_key_{time.time_ns()}"
    parent_conn, child_conn = ctx.Pipe()

    # Launch worker that acquires lock with 1.0s TTL and calls os._exit(0)
    runtime_uri = _runtime_pg_uri()
    p = ctx.Process(
        target=_proc_hold_lock_and_die,
        args=(runtime_uri, tenant_id, recipient, crashed_key, child_conn),
    )
    p.start()
    p.join(timeout=5.0)

    acquired, err = parent_conn.recv()
    assert acquired is True, f"Worker failed to acquire initial lock: {err}"

    # Immediate attempt by surviving worker while lock is fresh (< 1.0s) must be rejected
    survivor_key = f"survivor_{time.time_ns()}"
    blocked_ok, blocked_err = pg_repo.acquire_recipient_lock(tenant_id, recipient, survivor_key)
    assert blocked_ok is False
    assert "ACTIVE_CALL_IN_FLIGHT" in blocked_err

    # Sleep past the 1.0s TTL
    time.sleep(1.2)

    # Trigger background stale-lock recovery
    recovered = pg_repo.recover_stale_locks()
    assert recovered >= 1

    # Now surviving worker acquires lock cleanly
    clean_ok, clean_err = pg_repo.acquire_recipient_lock(tenant_id, recipient, survivor_key)
    assert clean_ok is True, f"Failed to acquire lock after stale recovery: {clean_err}"

    pg_repo.release_recipient_lock(tenant_id, recipient, survivor_key)


def test_e6_ambiguous_timeout_persistence_and_reconciliation(pg_repo: PostgresTelephonyRepository):
    """E6: Ambiguous timeout persists across connection disruption and blocks re-dispatch until reconciled."""
    tenant_id = f"tenant_ambig_e6_{time.time_ns()}"
    idemp_key = f"idemp_ambig_{time.time_ns()}"
    recipient = "+15556660001"

    # Step 1: Initial dispatch
    ok, _, _ = pg_repo.register_idempotency_dispatch(tenant_id, idemp_key, "twilio", recipient)
    assert ok is True

    # Step 2: Record ambiguous timeout outcome (e.g. carrier gateway 504 Gateway Timeout)
    pg_repo.record_dispatch_result(
        tenant_id=tenant_id,
        idempotency_key=idemp_key,
        status=DispatchStatus.AMBIGUOUS_TIMEOUT,
        notes="Simulated 504 Gateway Timeout during carrier POST /Calls",
    )

    # Step 3: Immediate re-dispatch must be rejected as RECONCILIATION_REQUIRED
    retry_ok, retry_err, _ = pg_repo.register_idempotency_dispatch(tenant_id, idemp_key, "twilio", recipient)
    assert retry_ok is False
    assert "RECONCILIATION_REQUIRED" in retry_err

    # Step 4: Simulate complete process restart: close repo, open brand new repo instance
    pg_repo.close()
    fresh_repo = PostgresTelephonyRepository(_verified_scratch_uri(), pool_min_size=2, pool_max_size=5)
    try:
        # Re-dispatch on new repo instance must STILL be rejected (durable persistence)
        fresh_retry_ok, fresh_retry_err, _ = fresh_repo.register_idempotency_dispatch(
            tenant_id, idemp_key, "twilio", recipient
        )
        assert fresh_retry_ok is False
        assert "RECONCILIATION_REQUIRED" in fresh_retry_err

        # Step 5: Perform carrier out-of-band reconciliation (carrier confirms call was never placed)
        rec_ok, rec_msg = fresh_repo.reconcile_ambiguous_call(
            tenant_id=tenant_id,
            idempotency_key=idemp_key,
            confirmed_carrier_status="failed",
        )
        assert rec_ok is True
        assert "Reconciled" in rec_msg

        # Step 6: After reconciliation, new dispatch with a fresh key succeeds
        new_key = f"idemp_after_rec_{time.time_ns()}"
        resumed_ok, _, _ = fresh_repo.register_idempotency_dispatch(
            tenant_id, new_key, "twilio", recipient
        )
        assert resumed_ok is True
    finally:
        fresh_repo.close()


def test_e7_connection_pool_exhaustion_and_graceful_recovery(pg_repo: PostgresTelephonyRepository):
    """E7: Verifies connection pool behavior when concurrency exceeds pool_max_size."""
    # Create small pool: min 1, max 2, short timeout 0.5s
    repo = PostgresTelephonyRepository(
        _verified_scratch_uri(),
        pool_min_size=1,
        pool_max_size=2,
        pool_timeout=0.5,
    )
    tenant_id = f"tenant_pool_e7_{time.time_ns()}"

    try:
        # Check initial stats
        stats = repo.pool_stats
        assert stats["pool_max"] == 2

        # Borrow both connections simultaneously
        with repo._connection() as conn1:
            with repo._connection() as conn2:
                # Both connections are checked out. A 3rd attempt will exceed pool and time out
                with pytest.raises(Exception) as exc_info:
                    with repo._connection() as conn3:
                        pass
                assert isinstance(exc_info.value, PoolTimeout) or "connection" in str(exc_info.value).lower()

        # After releasing conn1 and conn2, pool must immediately recover and service requests
        ok, err = repo.acquire_recipient_lock(tenant_id, "+15553330001", "recovered_key")
        assert ok is True
        repo.release_recipient_lock(tenant_id, "+15553330001", "recovered_key")
    finally:
        repo.close()

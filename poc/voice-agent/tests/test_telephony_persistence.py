"""Unit tests for the durable SQLite telephony persistence repository.

Validates:
1. Atomic recipient lock acquisition and active-call collision blocking.
2. Unique constraints on idempotency keys.
3. Transactional state transitions (pending -> dispatched / failed).
4. Ambiguous timeout state retention.
5. Lock expiration and crash recovery.
6. Multi-tenant isolation (Tenant A cannot access or modify Tenant B records).
7. Webhook event deduplication.
"""

from __future__ import annotations

import time
import pytest

from src.telephony.circuit_breaker import DispatchStatus
from src.telephony.persistence import SqliteTelephonyRepository


def test_atomic_recipient_lock_and_collision_blocking():
    repo = SqliteTelephonyRepository(db_path=":memory:")

    # 1. Tenant Alpha acquires lock for Recipient 1
    ok1, err1 = repo.acquire_recipient_lock(
        tenant_id="tenant_alpha",
        recipient_number="+14155550199",
        idempotency_key="idemp_001",
        ttl_seconds=60.0,
    )
    assert ok1 is True
    assert err1 is None

    # 2. Second attempt for same recipient by different call key is blocked
    ok2, err2 = repo.acquire_recipient_lock(
        tenant_id="tenant_alpha",
        recipient_number="+14155550199",
        idempotency_key="idemp_002",
        ttl_seconds=60.0,
    )
    assert ok2 is False
    assert "ACTIVE_CALL_IN_FLIGHT" in err2

    # 3. Releasing call allows new lock
    released = repo.release_recipient_lock("tenant_alpha", "+14155550199", "idemp_001")
    assert released is True

    ok3, err3 = repo.acquire_recipient_lock(
        tenant_id="tenant_alpha",
        recipient_number="+14155550199",
        idempotency_key="idemp_002",
        ttl_seconds=60.0,
    )
    assert ok3 is True
    assert err3 is None


def test_lock_crash_recovery_after_expiry():
    repo = SqliteTelephonyRepository(db_path=":memory:")

    # Acquire lock with short TTL (0.1s)
    repo.acquire_recipient_lock(
        tenant_id="tenant_alpha",
        recipient_number="+14155550199",
        idempotency_key="idemp_crash_key",
        ttl_seconds=0.1,
    )

    # Let lock expire
    time.sleep(0.15)

    # Automated crash recovery cleans up expired locks
    recovered = repo.recover_stale_locks()
    assert recovered >= 1

    # New call can now acquire lock without deadlock
    ok, err = repo.acquire_recipient_lock(
        tenant_id="tenant_alpha",
        recipient_number="+14155550199",
        idempotency_key="idemp_new_key",
        ttl_seconds=60.0,
    )
    assert ok is True


def test_idempotency_duplicate_blocking_and_ambiguous_state():
    repo = SqliteTelephonyRepository(db_path=":memory:")

    # 1. First dispatch registration
    ok1, err1, _ = repo.register_idempotency_dispatch(
        tenant_id="tenant_alpha",
        idempotency_key="key_idemp_100",
        carrier="twilio",
        to_number="+14155550100",
    )
    assert ok1 is True

    # 2. Duplicate dispatch attempt is blocked
    ok2, err2, _ = repo.register_idempotency_dispatch(
        tenant_id="tenant_alpha",
        idempotency_key="key_idemp_100",
        carrier="twilio",
        to_number="+14155550100",
    )
    assert ok2 is False
    assert "DUPLICATE_IDEMPOTENCY_KEY" in err2

    # 3. Simulate Ambiguous Timeout
    repo.record_dispatch_result(
        tenant_id="tenant_alpha",
        idempotency_key="key_idemp_100",
        status=DispatchStatus.AMBIGUOUS_TIMEOUT,
        notes="HTTP 504 Gateway Timeout",
    )

    # 4. Attempting to dispatch again while ambiguous is blocked (mandatory reconciliation)
    ok3, err3, _ = repo.register_idempotency_dispatch(
        tenant_id="tenant_alpha",
        idempotency_key="key_idemp_100",
        carrier="twilio",
        to_number="+14155550100",
    )
    assert ok3 is False
    assert "RECONCILIATION_REQUIRED" in err3

    # 5. Reconcile: Carrier confirms call was aborted/never placed
    recon_ok, recon_msg = repo.reconcile_ambiguous_call(
        tenant_id="tenant_alpha",
        idempotency_key="key_idemp_100",
        confirmed_carrier_status="failed",
    )
    assert recon_ok is True
    assert "Verified call never placed" in recon_msg


def test_multi_tenant_isolation():
    repo = SqliteTelephonyRepository(db_path=":memory:")

    # Tenant Alpha locks +14155550199
    repo.acquire_recipient_lock("tenant_alpha", "+14155550199", "idemp_alpha", ttl_seconds=60.0)

    # Tenant Beta can lock +14155550199 independently without cross-tenant conflict
    ok_beta, _ = repo.acquire_recipient_lock("tenant_beta", "+14155550199", "idemp_beta", ttl_seconds=60.0)
    assert ok_beta is True

    # Tenant Beta cannot reconcile or release Tenant Alpha's call
    released_by_beta = repo.release_recipient_lock("tenant_beta", "+14155550199", "idemp_alpha")
    assert released_by_beta is False


def test_webhook_event_deduplication():
    repo = SqliteTelephonyRepository(db_path=":memory:")

    ok1, err1 = repo.record_webhook_event(
        tenant_id="tenant_alpha",
        event_id="evt_unique_12345",
        carrier="twilio",
        payload_hash="a1b2c3d4",
    )
    assert ok1 is True

    # Replayed event with same event_id is rejected
    ok2, err2 = repo.record_webhook_event(
        tenant_id="tenant_alpha",
        event_id="evt_unique_12345",
        carrier="twilio",
        payload_hash="a1b2c3d4",
    )
    assert ok2 is False
    assert "DUPLICATE_WEBHOOK_EVENT" in err2

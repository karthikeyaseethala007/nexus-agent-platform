"""
Nexus Model Manager: Durable Tool Execution State Machine Tests
Phase 3A.3.1 Security Remediation

Validates:
1. Complete durable lifecycle: PENDING -> EXECUTING -> COMMITTED / FAILED / UNKNOWN.
2. Intent registration before dispatch.
3. Rejection of same execution ID with conflicting arguments (ConflictingToolExecutionError).
4. Prevention of concurrent duplicate execution (ConcurrentToolExecutionError).
5. Result persisted before reporting success.
6. Ambiguous side-effect failures transition to UNKNOWN / RECONCILIATION_REQUIRED.
7. Blocking blind retries on UNKNOWN executions (AmbiguousToolExecutionError).
8. Downstream reconciliation mechanism for UNKNOWN executions.
9. Process restart and crash recovery (stale heartbeat transition to UNKNOWN).
10. Human approval workflow for sensitive operations (PENDING_APPROVAL).
"""

import os
import pytest
import time

from src.core.model_persistence import (
    PostgresModelRepository,
    ConflictingToolExecutionError,
    ConcurrentToolExecutionError,
    AmbiguousToolExecutionError,
    InvalidStateTransitionError,
    psycopg,
)

from src.core.db_config import get_runtime_db_url, get_migration_db_url

def _runtime_pg_uri() -> str:
    return get_runtime_db_url()


def _migration_pg_uri() -> str:
    return get_migration_db_url()


TEST_MASTER_KEK = b"nexus_test_master_kek_32bytes_k!"


@pytest.fixture(scope="module")
def model_repo():
    if psycopg is None:
        pytest.skip("psycopg is not installed")
    runtime_uri = _runtime_pg_uri()
    migration_uri = _migration_pg_uri()
    try:
        repo = PostgresModelRepository(runtime_uri, master_kek=TEST_MASTER_KEK)
    except Exception as e:
        pytest.skip(f"Local PostgreSQL not reachable at {runtime_uri}: {e}")

    # Clean executions table before suite using admin connection
    with psycopg.connect(migration_uri, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE model_tool_executions RESTART IDENTITY;")

    return repo


@pytest.mark.integration
def test_tool_execution_lifecycle_success(model_repo: PostgresModelRepository):
    """PENDING -> EXECUTING -> COMMITTED with result persisted."""
    tenant_id = "tenant_tool_lifecycle_01"
    exec_id = "exec_wire_transfer_001"
    tool_name = "wire_transfer"
    args = {"amount": 5000.0, "recipient_iban": "DE89370400440532013000"}

    # 1. Register intent -> PENDING
    assert model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args) is True
    status, payload = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "PENDING"
    assert payload is None

    # 2. Start execution -> EXECUTING
    assert model_repo.start_tool_execution(tenant_id, exec_id) is True
    status, _ = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "EXECUTING"

    # 3. Commit execution -> COMMITTED
    result = {"status": "SUCCESS", "tx_id": "tx_wire_998877", "settled": True}
    model_repo.commit_tool_execution(tenant_id, exec_id, result)

    status, committed_payload = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "COMMITTED"
    assert committed_payload["tx_id"] == "tx_wire_998877"

    # 4. Subsequent register intent returns False (already executed)
    assert model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args) is False


@pytest.mark.integration
def test_reject_conflicting_arguments_same_id(model_repo: PostgresModelRepository):
    """Rejects the same execution ID when submitted with different arguments."""
    tenant_id = "tenant_tool_conflict_02"
    exec_id = "exec_dispatch_payment_002"
    tool_name = "dispatch_payment"

    original_args = {"amount": 100.0, "currency": "USD"}
    model_repo.register_tool_execution(tenant_id, exec_id, tool_name, original_args)

    conflicting_args = {"amount": 200.0, "currency": "USD"}
    with pytest.raises(ConflictingToolExecutionError) as exc:
        model_repo.register_tool_execution(tenant_id, exec_id, tool_name, conflicting_args)
    assert "conflicting arguments" in str(exc.value)


@pytest.mark.integration
def test_reject_conflicting_tool_name_same_id(model_repo: PostgresModelRepository):
    """Rejects the same execution ID when submitted with a different tool name."""
    tenant_id = "tenant_tool_conflict_03"
    exec_id = "exec_dual_identity_003"

    model_repo.register_tool_execution(tenant_id, exec_id, "transfer_funds", {"dest": "A"})
    with pytest.raises(ConflictingToolExecutionError) as exc:
        model_repo.register_tool_execution(tenant_id, exec_id, "delete_account", {"dest": "A"})
    assert "conflicting arguments" in str(exc.value)


@pytest.mark.integration
def test_prevent_concurrent_duplicate_execution(model_repo: PostgresModelRepository):
    """Prevents concurrent duplicate execution when a tool is currently in EXECUTING state."""
    tenant_id = "tenant_tool_concurrent_04"
    exec_id = "exec_in_flight_004"
    tool_name = "charge_credit_card"
    args = {"card_token": "tok_visa_4242", "amount": 49.99}

    model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)
    model_repo.start_tool_execution(tenant_id, exec_id)

    # In flight: another registration attempt must raise ConcurrentToolExecutionError
    with pytest.raises(ConcurrentToolExecutionError) as exc:
        model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)
    assert "currently in-flight" in str(exc.value)

    # Starting execution again must fail
    with pytest.raises(ConcurrentToolExecutionError):
        model_repo.start_tool_execution(tenant_id, exec_id)


@pytest.mark.integration
def test_ambiguous_failure_and_reconciliation(model_repo: PostgresModelRepository):
    """
    Validates handling of ambiguous failures (e.g. downstream network timeout):
    1. Execution fails with is_ambiguous=True -> status becomes UNKNOWN.
    2. Blind retries are blocked with AmbiguousToolExecutionError.
    3. Reconcile method resolves UNKNOWN state into COMMITTED.
    """
    tenant_id = "tenant_tool_ambiguous_05"
    exec_id = "exec_external_settlement_005"
    tool_name = "external_settlement"
    args = {"batch_id": "batch_9901"}

    model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)
    model_repo.start_tool_execution(tenant_id, exec_id)

    # Downstream network timed out after request was dispatched!
    model_repo.fail_tool_execution(
        tenant_id, exec_id, "HTTP 504 Gateway Timeout connecting to downstream payment network", is_ambiguous=True
    )

    status, _ = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "UNKNOWN"

    # Blind retry is blocked!
    with pytest.raises(AmbiguousToolExecutionError) as exc:
        model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)
    assert "reconciliation is required before retry" in str(exc.value)

    # Reconciliation by automated worker or administrator confirms transaction succeeded
    reconciled_result = {"downstream_id": "settled_445566", "status": "VERIFIED_SETTLED"}
    model_repo.reconcile_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        resolution="COMMITTED",
        result_payload=reconciled_result,
        notes="Confirmed settled via downstream reconciliation report.",
    )

    status, payload = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "COMMITTED"
    assert payload["status"] == "VERIFIED_SETTLED"


@pytest.mark.integration
def test_process_restart_crash_recovery(model_repo: PostgresModelRepository):
    """
    Crash Recovery:
    Executions left in EXECUTING with stale heartbeat are recovered into UNKNOWN.
    They are NEVER blindly retried.
    """
    tenant_id = "tenant_tool_crash_06"
    exec_id = "exec_crashed_worker_006"
    tool_name = "stock_trade"
    args = {"symbol": "AAPL", "quantity": 100}

    # Simulate worker starting execution then crashing
    import hashlib
    import json
    args_hash = hashlib.sha256(json.dumps(args, sort_keys=True).encode("utf-8")).hexdigest()

    with model_repo.tenant_context(tenant_id) as cur:
        stale_time = time.time() - 120.0  # 2 minutes ago
        cur.execute(
            """
            INSERT INTO model_tool_executions
            (tenant_id, tool_execution_id, tool_name, arguments_hash, status,
             reconciliation_required, requires_human_approval, created_at, updated_at, heartbeat_at, executed_at)
            VALUES (%s, %s, %s, %s, 'EXECUTING', FALSE, FALSE, %s, %s, %s, %s);
            """,
            (tenant_id, exec_id, tool_name, args_hash, stale_time, stale_time, stale_time, stale_time),
        )

    # Run recovery scan (threshold 60s)
    recovered = model_repo.recover_stale_executions(stale_timeout_sec=60.0)
    assert any(r["tool_execution_id"] == exec_id for r in recovered)

    # Status must now be UNKNOWN with reconciliation_required=True
    status, _ = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "UNKNOWN"

    with pytest.raises(AmbiguousToolExecutionError):
        model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)


@pytest.mark.integration
def test_human_approval_workflow(model_repo: PostgresModelRepository):
    """Sensitive business operations enter PENDING_APPROVAL and cannot start without approval."""
    from tests.conftest import mint_test_principal_token

    tenant_id = "tenant_tool_approval_07"
    exec_id = "exec_sensitive_delete_007"
    tool_name = "delete_customer_database"
    args = {"customer_id": "cust_12345"}

    req_token = mint_test_principal_token(
        principal_id="operator_alice",
        tenant_id=tenant_id,
        permissions=["tool:execute"],
    )

    # Register with requires_human_approval=True using verified request token
    model_repo.register_tool_execution(
        tenant_id,
        exec_id,
        tool_name,
        args,
        requires_human_approval=True,
        request_token=req_token,
    )

    status, _ = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "PENDING_APPROVAL"

    # Starting execution without approval is blocked
    with pytest.raises((InvalidStateTransitionError, ConcurrentToolExecutionError)):
        model_repo.start_tool_execution(tenant_id, exec_id)


@pytest.mark.integration
def test_external_payment_crash_recovery_and_reconciliation(model_repo: PostgresModelRepository):
    """
    Validates external payment crash recovery scenario:
    1. Tool sends external payment request (e.g. $500 transfer with idempotency key).
    2. External payment provider accepts and charges transaction (returns external tx_id: ch_live_998877).
    3. Nexus process crashes before recording COMMITTED in database.
    4. Nexus restarts: stale execution recovery moves record from EXECUTING to UNKNOWN with reconciliation_required=True.
    5. Tool or caller retrying the payment with same ID is strictly blocked with AmbiguousToolExecutionError.
    6. System reconciles using external idempotency reference into COMMITTED without repeating the payment.
    7. Subsequent queries return the committed charge cleanly.
    """
    tenant_id = "tenant_fin_corp_08"
    exec_id = "pay_intent_20261124_001"
    tool_name = "process_wire_payment"
    args = {
        "amount": 500.00,
        "currency": "USD",
        "destination_iban": "DE89370400440532013000",
        "idempotency_key": "idemp_wire_abc123",
    }

    # Clean up any leftover test data under tenant context
    with model_repo.tenant_context(tenant_id) as cur:
        cur.execute("DELETE FROM model_tool_executions WHERE tool_execution_id = %s;", (exec_id,))

    # 1. Register and dispatch payment
    model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)
    model_repo.start_tool_execution(tenant_id, exec_id)

    # 2. Simulate external acceptance, but Nexus crashes before DB commit:
    # Worker is dead; heartbeat lapses
    stale_past = time.time() - 300.0
    with model_repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "UPDATE model_tool_executions SET heartbeat_at = %s WHERE tool_execution_id = %s;",
            (stale_past, exec_id),
        )

    # 3. Nexus restarts; recovery daemon detects stale execution
    recovered = model_repo.recover_stale_executions(stale_timeout_sec=60.0)
    assert any(r["tool_execution_id"] == exec_id for r in recovered)

    # Status is UNKNOWN
    status, _ = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "UNKNOWN"

    # 4. Caller attempts to re-execute payment: STRICTLY BLOCKED from double-charging!
    with pytest.raises(AmbiguousToolExecutionError) as exc_info:
        model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)
    assert "reconciliation is required before retry" in str(exc_info.value)

    # 5. External payment reconciler checks external payment gateway with idempotency_key 'idemp_wire_abc123'
    # External gateway reports: Charge ch_live_998877 was captured!
    external_tx_ref = "ch_live_998877"
    model_repo.reconcile_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        resolution="COMMITTED",
        result_payload={"charge_id": external_tx_ref, "amount_cents": 50000, "status": "succeeded"},
        notes=f"Reconciled via external gateway lookup for idempotency key {args['idempotency_key']}",
    )

    # 6. Verify final committed state: payment recorded, zero duplicate charge
    status, payload = model_repo.get_tool_execution(tenant_id, exec_id)
    assert status == "COMMITTED"
    assert payload["charge_id"] == "ch_live_998877"


@pytest.mark.integration
def test_invalid_state_transition_guarded(model_repo: PostgresModelRepository):
    """Attempting to commit or fail an execution that is not in EXECUTING raises InvalidStateTransitionError."""
    tenant_id = "tenant_tool_guard_09"
    exec_id = "exec_guarded_trans_009"
    tool_name = "test_guard"
    args = {"param": "val"}

    # 1. Register intent -> PENDING
    model_repo.register_tool_execution(tenant_id, exec_id, tool_name, args)

    # 2. Directly calling commit without start (PENDING -> COMMITTED) must be blocked
    with pytest.raises(InvalidStateTransitionError) as exc:
        model_repo.commit_tool_execution(tenant_id, exec_id, {"done": True})
    assert "expected EXECUTING" in str(exc.value)

    # 3. Directly calling fail without start (PENDING -> FAILED) must be blocked
    with pytest.raises(InvalidStateTransitionError) as exc:
        model_repo.fail_tool_execution(tenant_id, exec_id, "Error occurred")
    assert "expected EXECUTING" in str(exc.value)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_model_manager_execute_tool_call_durable_integration(model_repo: PostgresModelRepository):
    """Validates ModelManager.execute_tool_call integrated with durable PostgresModelRepository."""
    from src.core.model_manager import ModelManager, ToolCall

    mm = ModelManager(persistence=model_repo)
    tenant_id = "tenant_mm_dispatch_10"
    exec_id = f"tc_durable_{int(time.time() * 1000)}"

    tool_call = ToolCall(id=exec_id, name="calc_sum", arguments={"a": 10, "b": 25})

    def calc_tool(a: int, b: int):
        return {"sum": a + b}

    # 1. First execution -> COMMITTED
    res1 = await mm.execute_tool_call(tenant_id, tool_call, calc_tool)
    assert res1["status"] == "COMMITTED"
    assert res1["result"]["sum"] == 35
    assert res1["deduplicated"] is False

    # 2. Second execution with same ID -> Returns deduplicated cached result
    res2 = await mm.execute_tool_call(tenant_id, tool_call, calc_tool)
    assert res2["status"] == "COMMITTED"
    assert res2["result"]["sum"] == 35
    assert res2["deduplicated"] is True

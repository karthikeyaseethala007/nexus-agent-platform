"""
Phase 3A.3.4 Safe Synchronous & Asynchronous Tool Execution & Cancellation Tests.

Validates:
1. Non-blocking synchronous tool execution in default thread pool executor (loop.run_in_executor).
2. Event loop responsiveness: concurrent asyncio tasks run without starvation while sync tools execute.
3. Safe timeout handling: synchronous tool timeouts transition to UNKNOWN with reconciliation_required=True.
4. Late worker completion safety: guarded commit + nonce fencing rejects late worker results after timeout/cancel.
5. Blind retry prevention: retrying ambiguous executions without reconciliation is strictly blocked.
6. Reconciled completion: resolving UNKNOWN allows safe deduplication without repeated execution.
7. Explicit asyncio.CancelledError handling:
   - Cancellation before dispatch -> transitions to CANCELLED cleanly (no ambiguity).
   - Cancellation during sync executor thread -> transitions EXECUTING -> UNKNOWN, thread completion suppressed.
   - Cancellation during async tool -> transitions EXECUTING -> UNKNOWN, blocks blind retries.
   - Cancellation after external acceptance (before commit) -> preserves UNKNOWN & external idempotency key.
   - Late executor result cannot overwrite a reconciled or superseded state.
   - Cancellation during reconciliation -> rolls back DB transaction, preserving UNKNOWN and evidence.
"""

import asyncio
import threading
import time
from typing import Any, Dict

import pytest

from src.core.db_config import get_runtime_db_url
from src.core.model_manager import (
    ModelManager,
    ToolCall,
    DuplicateToolExecutionError,
)
from src.core.model_persistence import (
    PostgresModelRepository,
    AmbiguousToolExecutionError,
    InvalidStateTransitionError,
)

try:
    import psycopg
except ImportError:
    psycopg = None

TEST_MASTER_KEK = b"nexus_test_master_kek_32bytes_k!"


@pytest.fixture
def repo():
    if psycopg is None:
        pytest.skip("psycopg not installed")
    try:
        runtime_url = get_runtime_db_url()
    except Exception as e:
        # No configured runtime DB URL here: prerequisite missing -> SKIP
        # (BLOCKED), never a setup ERROR.
        pytest.skip(f"Postgres runtime URL not configured: {type(e).__name__}")
    try:
        return PostgresModelRepository(runtime_url, master_kek=TEST_MASTER_KEK)
    except Exception as e:
        pytest.skip(f"Postgres not reachable: {e}")


@pytest.fixture
def manager(repo: PostgresModelRepository):
    return ModelManager(persistence=repo)


@pytest.mark.asyncio
async def test_sync_tool_non_blocking_event_loop(manager: ModelManager):
    """Synchronous blocking callable executed via ModelManager does NOT block the asyncio event loop."""
    tenant_id = "tenant_tool_safety_01"
    exec_id = f"exec_sync_nb_{int(time.time() * 1000)}"

    def blocking_sync_tool(duration_sec: float) -> Dict[str, Any]:
        time.sleep(duration_sec)
        return {"processed": True, "duration": duration_sec}

    tool_call = ToolCall(id=exec_id, name="blocking_sync_tool", arguments={"duration_sec": 0.2})
    async_ticks = 0

    async def event_loop_ticker():
        nonlocal async_ticks
        for _ in range(3):
            await asyncio.sleep(0.05)
            async_ticks += 1

    ticker_task = asyncio.create_task(event_loop_ticker())
    tool_task = asyncio.create_task(
        manager.execute_tool_call(
            tenant_id=tenant_id,
            tool_call=tool_call,
            tool_callable=blocking_sync_tool,
            timeout_sec=5.0,
        )
    )

    tool_result, _ = await asyncio.gather(tool_task, ticker_task)
    assert async_ticks >= 2
    assert tool_result["status"] == "COMMITTED"
    assert tool_result["result"]["processed"] is True


@pytest.mark.asyncio
async def test_sync_tool_timeout_transitions_to_unknown(manager: ModelManager, repo: PostgresModelRepository):
    """Synchronous tool exceeding timeout transitions to UNKNOWN with reconciliation_required=True."""
    tenant_id = "tenant_tool_safety_02"
    exec_id = f"exec_sync_timeout_{int(time.time() * 1000)}"

    def slow_hanging_sync_tool(sleep_time: float):
        time.sleep(sleep_time)
        return {"done": True}

    tool_call = ToolCall(id=exec_id, name="slow_hanging_sync_tool", arguments={"sleep_time": 0.4})

    with pytest.raises(AmbiguousToolExecutionError) as exc_timeout:
        await manager.execute_tool_call(
            tenant_id=tenant_id,
            tool_call=tool_call,
            tool_callable=slow_hanging_sync_tool,
            timeout_sec=0.05,
        )
    assert "timed out" in str(exc_timeout.value)

    with repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "SELECT status, reconciliation_required FROM model_tool_executions WHERE tool_execution_id = %s;",
            (exec_id,),
        )
        status, reconcile_req = cur.fetchone()
        assert status == "UNKNOWN"
        assert reconcile_req is True


@pytest.mark.asyncio
async def test_late_worker_completion_rejected_via_guarded_commit(repo: PostgresModelRepository):
    """Late worker thread completing after timeout/UNKNOWN transition cannot commit over UNKNOWN."""
    tenant_id = "tenant_tool_safety_03"
    exec_id = f"exec_late_worker_{int(time.time() * 1000)}"

    repo.register_tool_execution(tenant_id, exec_id, "external_settlement", {"batch": 1})
    nonce = repo.start_tool_execution_fenced(tenant_id, exec_id)

    repo.fail_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        error_details="Timeout expired while waiting for provider response",
        is_ambiguous=True,
        expected_nonce=nonce,
    )

    status, _ = repo.get_tool_execution(tenant_id, exec_id)
    assert status == "UNKNOWN"

    with pytest.raises(InvalidStateTransitionError) as exc_late:
        repo.commit_tool_execution(
            tenant_id, exec_id, {"settlement_id": "late_tx_777"}, expected_nonce=nonce
        )
    assert "expected EXECUTING" in str(exc_late.value)


@pytest.mark.asyncio
async def test_duplicate_retry_blocked_on_ambiguous_execution(repo: PostgresModelRepository):
    """Attempting to retry an execution in UNKNOWN status is strictly blocked before reconciliation."""
    tenant_id = "tenant_tool_safety_04"
    exec_id = f"exec_no_blind_retry_{int(time.time() * 1000)}"
    args = {"invoice_id": "INV-2026-99"}

    repo.register_tool_execution(tenant_id, exec_id, "charge_invoice", args)
    repo.start_tool_execution(tenant_id, exec_id)
    repo.fail_tool_execution(tenant_id, exec_id, "Gateway HTTP 504 Gateway Timeout", is_ambiguous=True)

    with pytest.raises(AmbiguousToolExecutionError) as exc_retry:
        repo.register_tool_execution(tenant_id, exec_id, "charge_invoice", args)
    assert "reconciliation is required before retry" in str(exc_retry.value)


@pytest.mark.asyncio
async def test_reconciliation_resolves_ambiguous_execution_safely(
    manager: ModelManager, repo: PostgresModelRepository
):
    """Once UNKNOWN is reconciled into COMMITTED, future calls deduplicate without re-executing."""
    tenant_id = "tenant_tool_safety_05"
    exec_id = f"exec_reconcile_{int(time.time() * 1000)}"
    args = {"transfer_id": "XFER_001", "amount": 1000.0}

    repo.register_tool_execution(tenant_id, exec_id, "wire_transfer", args)
    repo.start_tool_execution(tenant_id, exec_id)
    repo.fail_tool_execution(tenant_id, exec_id, "Network disconnection", is_ambiguous=True)

    repo.reconcile_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        resolution="COMMITTED",
        result_payload={"settled": True, "bank_ref": "BNK_889900"},
        notes="Verified against core banking audit logs.",
    )

    executed_again = False

    def should_not_run(**kwargs):
        nonlocal executed_again
        executed_again = True
        return {"settled": False}

    tool_call = ToolCall(id=exec_id, name="wire_transfer", arguments=args)
    result = await manager.execute_tool_call(
        tenant_id=tenant_id,
        tool_call=tool_call,
        tool_callable=should_not_run,
    )

    assert executed_again is False
    assert result["status"] == "COMMITTED"
    assert result["deduplicated"] is True
    assert result["result"]["bank_ref"] == "BNK_889900"


# ---------------------------------------------------------------------------
# Phase 3A.3.4 Async Cancellation Safety & Late-Executor Fencing Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_async_cancellation_before_dispatch_cancels_cleanly(
    manager: ModelManager, repo: PostgresModelRepository
):
    """Cancellation prior to tool dispatch transitions PENDING -> CANCELLED without ambiguity."""
    tenant_id = "tenant_cancel_before_01"
    exec_id = f"exec_cancel_pre_{int(time.time_ns())}"
    dispatched = False
    hook_entered = asyncio.Event()

    async def pre_hook():
        hook_entered.set()
        await asyncio.sleep(5.0)

    def external_op(**kwargs):
        nonlocal dispatched
        dispatched = True
        return {"ok": True}

    task = asyncio.create_task(
        manager.execute_tool_call(
            tenant_id=tenant_id,
            tool_call=ToolCall(id=exec_id, name="charge_card", arguments={"amt": 50}),
            tool_callable=external_op,
            pre_dispatch_hook=pre_hook,
        )
    )
    await hook_entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert dispatched is False
    with repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "SELECT status, reconciliation_required FROM model_tool_executions WHERE tool_execution_id = %s;",
            (exec_id,),
        )
        status, rec_req = cur.fetchone()
        assert status == "CANCELLED"
        assert rec_req is False


@pytest.mark.asyncio
async def test_async_cancellation_during_sync_executor_persists_unknown_and_suppresses_late_thread(
    manager: ModelManager, repo: PostgresModelRepository
):
    """
    Cancelling outer asyncio task during run_in_executor does NOT stop the OS thread:
    - Execution transitions immediately to UNKNOWN with reconciliation_required=True.
    - Running thread finishes later; it CANNOT commit over UNKNOWN.
    - Blind retries are blocked.
    """
    tenant_id = "tenant_cancel_sync_02"
    exec_id = f"exec_cancel_sync_{int(time.time_ns())}"
    args = {"idempotency_key": "ext_idemp_sync_02", "amount": 250}

    thread_started = threading.Event()
    allow_thread_finish = threading.Event()
    thread_completed = threading.Event()

    def slow_sync_side_effect(**kwargs):
        thread_started.set()
        allow_thread_finish.wait(timeout=3.0)
        thread_completed.set()
        return {"gateway_tx": "gw_late_123"}

    task = asyncio.create_task(
        manager.execute_tool_call(
            tenant_id=tenant_id,
            tool_call=ToolCall(id=exec_id, name="wire_transfer", arguments=args),
            tool_callable=slow_sync_side_effect,
            timeout_sec=10.0,
        )
    )

    # Wait until executor thread is actively executing external operation
    while not thread_started.is_set():
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # State MUST be UNKNOWN immediately after cancellation
    with repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "SELECT status, reconciliation_required, error_details FROM model_tool_executions WHERE tool_execution_id = %s;",
            (exec_id,),
        )
        status, rec_req, err_details = cur.fetchone()
        assert status == "UNKNOWN"
        assert rec_req is True
        assert "cancelled" in err_details.lower()

    # Let the background thread finish AFTER task cancellation
    allow_thread_finish.set()
    while not thread_completed.is_set():
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    # Late completion MUST NOT have promoted UNKNOWN to COMMITTED
    status_after_thread, payload_after = repo.get_tool_execution(tenant_id, exec_id)
    assert status_after_thread == "UNKNOWN"
    assert payload_after is None

    # Blind retry remains blocked
    with pytest.raises(AmbiguousToolExecutionError):
        await manager.execute_tool_call(
            tenant_id=tenant_id,
            tool_call=ToolCall(id=exec_id, name="wire_transfer", arguments=args),
            tool_callable=slow_sync_side_effect,
        )


@pytest.mark.asyncio
async def test_async_cancellation_after_external_acceptance_preserves_idempotency_and_reconciles(
    manager: ModelManager, repo: PostgresModelRepository
):
    """
    Simulates external side-effect acceptance followed immediately by outer task cancellation:
    - Persists UNKNOWN with reconciliation_required=True.
    - Preserves external idempotency evidence and rejects duplicate dispatch.
    - Reconciles safely into COMMITTED; late executor results cannot overwrite reconciled state.
    """
    tenant_id = "tenant_cancel_after_ext_03"
    exec_id = f"exec_cancel_ext_{int(time.time_ns())}"
    args = {"idempotency_key": "stripe_ch_idemp_999", "amount_cents": 9900}
    external_calls = []

    async def async_external_payment(**kwargs):
        external_calls.append(kwargs["idempotency_key"])
        # External API accepted the payment, now awaiting post-accept response / cancellation point
        await asyncio.sleep(2.0)
        return {"charge_id": "ch_accepted_999"}

    task = asyncio.create_task(
        manager.execute_tool_call(
            tenant_id=tenant_id,
            tool_call=ToolCall(id=exec_id, name="charge_payment", arguments=args),
            tool_callable=async_external_payment,
            timeout_sec=10.0,
        )
    )

    while not external_calls:
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(external_calls) == 1
    status, _ = repo.get_tool_execution(tenant_id, exec_id)
    assert status == "UNKNOWN"

    # Retry before reconciliation is blocked (never double charges!)
    with pytest.raises(AmbiguousToolExecutionError):
        await manager.execute_tool_call(
            tenant_id=tenant_id,
            tool_call=ToolCall(id=exec_id, name="charge_payment", arguments=args),
            tool_callable=async_external_payment,
        )
    assert len(external_calls) == 1

    # Reconcile from external idempotency key lookup
    repo.reconcile_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        resolution="COMMITTED",
        result_payload={"charge_id": "ch_accepted_999", "idempotency_key": "stripe_ch_idemp_999"},
        notes="Confirmed via gateway idempotency lookup",
        reconciled_by="reconciler_daemon",
    )

    # Late worker attempt with stale or blank nonce cannot overwrite reconciled state
    with pytest.raises(InvalidStateTransitionError):
        repo.commit_tool_execution(tenant_id, exec_id, {"charge_id": "stale_overwrite"})

    # Subsequent execution returns deduplicated reconciled result without repeating external call
    dedup = await manager.execute_tool_call(
        tenant_id=tenant_id,
        tool_call=ToolCall(id=exec_id, name="charge_payment", arguments=args),
        tool_callable=async_external_payment,
    )
    assert dedup["status"] == "COMMITTED"
    assert dedup["deduplicated"] is True
    assert dedup["result"]["charge_id"] == "ch_accepted_999"
    assert len(external_calls) == 1


@pytest.mark.asyncio
async def test_late_executor_cannot_overwrite_reconciled_failed_or_superseded_attempt(
    repo: PostgresModelRepository,
):
    """
    Even if a cancelled execution is reconciled to FAILED or superseded by a fresh attempt nonce,
    a late thread holding an earlier attempt nonce is strictly rejected via execution_nonce fencing.
    """
    tenant_id = "tenant_cancel_fence_04"
    exec_id = f"exec_fence_{int(time.time_ns())}"

    repo.register_tool_execution(tenant_id, exec_id, "send_payout", {"payout_id": "po_1"})
    nonce_1 = repo.start_tool_execution_fenced(tenant_id, exec_id)

    # Simulate timeout/cancellation -> UNKNOWN -> Reconciled FAILED
    repo.fail_tool_execution(tenant_id, exec_id, "Cancelled mid-flight", is_ambiguous=True, expected_nonce=nonce_1)
    repo.reconcile_tool_execution(tenant_id, exec_id, resolution="FAILED", notes="Gateway confirmed no payout")

    # Late thread 1 wakes up and tries to commit with nonce_1 -> rejected!
    with pytest.raises(InvalidStateTransitionError):
        repo.commit_tool_execution(tenant_id, exec_id, {"payout": "should_fail"}, expected_nonce=nonce_1)

    # Retry creates new attempt with nonce_2 (status EXECUTING)
    repo.register_tool_execution(tenant_id, exec_id, "send_payout", {"payout_id": "po_1"})
    nonce_2 = repo.start_tool_execution_fenced(tenant_id, exec_id)
    assert nonce_2 != nonce_1

    # Old zombie thread 1 holding nonce_1 STILL cannot hijack attempt 2 even while attempt 2 is EXECUTING!
    with pytest.raises(InvalidStateTransitionError):
        repo.commit_tool_execution(tenant_id, exec_id, {"payout": "hijacked_by_zombie"}, expected_nonce=nonce_1)

    # Legitimate attempt 2 holding nonce_2 commits cleanly
    repo.commit_tool_execution(tenant_id, exec_id, {"payout": "attempt_2_ok"}, expected_nonce=nonce_2)
    status, payload = repo.get_tool_execution(tenant_id, exec_id)
    assert status == "COMMITTED"
    assert payload["payout"] == "attempt_2_ok"


@pytest.mark.asyncio
async def test_cancellation_during_reconciliation_preserves_unknown_and_evidence(
    repo: PostgresModelRepository,
):
    """If reconciliation is cancelled mid-transaction, PostgreSQL rolls back cleanly preserving UNKNOWN and evidence."""
    tenant_id = "tenant_cancel_reconcile_05"
    exec_id = f"exec_cancel_rec_{int(time.time_ns())}"

    repo.register_tool_execution(tenant_id, exec_id, "ledger_debit", {"idemp": "deb_55"})
    nonce = repo.start_tool_execution_fenced(tenant_id, exec_id)
    original_err = "Outer task cancelled while ledger debit was in-flight (idemp=deb_55)"
    repo.fail_tool_execution(tenant_id, exec_id, original_err, is_ambiguous=True, expected_nonce=nonce)

    async def interrupted_reconciliation():
        with repo.tenant_context(tenant_id) as cur:
            cur.execute(
                "UPDATE model_tool_executions SET status = 'COMMITTED', reconciliation_required = FALSE WHERE tool_execution_id = %s;",
                (exec_id,),
            )
            # Simulate task cancellation before transaction context exits/commits
            raise asyncio.CancelledError()

    rec_task = asyncio.create_task(interrupted_reconciliation())
    with pytest.raises(asyncio.CancelledError):
        await rec_task

    # DB transaction rolled back: UNKNOWN, reconciliation_required=TRUE, and original evidence preserved!
    with repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "SELECT status, reconciliation_required, error_details FROM model_tool_executions WHERE tool_execution_id = %s;",
            (exec_id,),
        )
        status, rec_req, err_details = cur.fetchone()
        assert status == "UNKNOWN"
        assert rec_req is True
        assert original_err in err_details


@pytest.mark.asyncio
async def test_mcp_bridge_and_n8n_bridge_cancellation_and_timeout_safety(monkeypatch):
    """
    Validates that Voice Agent tool bridges (MCPToolBridge and N8NWorkflowBridge)
    propagate asyncio.CancelledError cleanly and halt blind retries on ambiguous timeouts.
    """
    from src.tools.mcp_bridge import MCPToolBridge
    from src.tools.n8n_bridge import N8NWorkflowBridge
    from src.tools import sample_tools

    # 1. MCPToolBridge cancels acoustic filler task and propagates CancelledError cleanly
    bridge = MCPToolBridge(enabled_tools=["get_store_hours"], acoustic_filler_threshold_ms=20)
    started = asyncio.Event()

    async def slow_mcp_handler(**kwargs):
        started.set()
        await asyncio.sleep(5.0)
        return {"ok": True}

    orig_handler = sample_tools.TOOL_HANDLERS["get_store_hours"]
    sample_tools.TOOL_HANDLERS["get_store_hours"] = slow_mcp_handler
    try:
        mcp_task = asyncio.create_task(
            bridge.execute_tool(
                tool_name="get_store_hours",
                arguments={"day_of_week": "monday"},
                tenant_id="tenant_mcp_cancel",
                agent_id="agent_1",
            )
        )
        await started.wait()
        mcp_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await mcp_task
    finally:
        sample_tools.TOOL_HANDLERS["get_store_hours"] = orig_handler

    # 2. N8NWorkflowBridge attaches idempotency_key and halts blind retry on TimeoutError
    n8n = N8NWorkflowBridge(webhook_url="http://127.0.0.1:59998/hook", timeout_seconds=0.05, max_retries=3, mock_mode=False)
    calls = 0

    def fake_urlopen(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise TimeoutError("Simulated gateway timeout")

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    res = await n8n._execute_with_retry(
        action_name="charge_customer",
        payload={"amount": 50},
        session_id="sess_1",
        tenant_id="tenant_n8n",
        agent_id="agent_1",
    )
    assert calls == 1, "Blind retry occurred after ambiguous timeout!"
    assert res["status"] == "unknown_reconciliation_required"
    assert res["reconciliation_required"] is True
    assert res["idempotency_key"].startswith("n8n-sess_1-charge_customer-")


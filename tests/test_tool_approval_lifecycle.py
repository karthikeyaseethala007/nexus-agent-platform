"""
Phase 3A.3.4 Principal-Bound Human Approval Lifecycle & Authorization Tests.

Validates:
1. Complete approval state machine bound to verified signed JWT principals:
   PENDING_APPROVAL -> PENDING -> EXECUTING -> COMMITTED.
2. Fail-closed behavior when no authentication boundary (signing key) is configured.
3. Rejection of caller-supplied raw approver_id / requested_by strings without signed tokens.
4. Negative tests: forged/tampered/unsigned/expired JWTs, missing 'tool:approve' permission,
   cross-tenant approval attempts, self-approval (Separation of Duties), expired TTL,
   replay attempts, and altered tool name / arguments.
5. Concurrent approval race: atomic consumption ensures exactly one approver succeeds.
6. Authenticated rejection and cancellation lifecycles.
7. Cross-tenant isolation under PostgreSQL RLS.
"""

import concurrent.futures
import inspect
import secrets
import time
import jwt
import pytest

from src.core.auth import (
    AuthenticationBoundaryNotConfiguredError,
    CrossTenantPrincipalError,
    InsufficientPrincipalPermissionError,
    InvalidPrincipalTokenError,
    PrincipalAuthenticator,
)
from src.core.db_config import get_runtime_db_url
from src.core.model_persistence import (
    PostgresModelRepository,
    ApprovalExpiredError,
    ApprovalReplayError,
    UnauthorizedApproverError,
    ConflictingToolExecutionError,
    InvalidStateTransitionError,
    ModelPersistenceError,
)
from tests.conftest import mint_test_principal_token

try:
    import psycopg
except ImportError:
    psycopg = None

TEST_MASTER_KEK = b"nexus_test_master_kek_32bytes_k!"


@pytest.fixture
def repo():
    if psycopg is None:
        pytest.skip("psycopg not installed")
    runtime_url = get_runtime_db_url()
    return PostgresModelRepository(runtime_url, master_kek=TEST_MASTER_KEK)


@pytest.mark.unit
def test_approve_signature_has_no_raw_approver_id_parameter():
    """Ensures approve_tool_execution requires approval_token and does not accept raw approver_id strings."""
    sig = inspect.signature(PostgresModelRepository.approve_tool_execution)
    assert "approver_id" not in sig.parameters
    assert "approval_token" in sig.parameters


@pytest.mark.integration
def test_missing_authentication_boundary_fails_closed(monkeypatch):
    """If no authentication boundary (NEXUS_JWT_SIGNING_KEY) is configured, approvals fail closed."""
    if psycopg is None:
        pytest.skip("psycopg not installed")

    monkeypatch.delenv("NEXUS_JWT_SIGNING_KEY", raising=False)
    repo_unauth = PostgresModelRepository(get_runtime_db_url(), master_kek=TEST_MASTER_KEK, authenticator=None)

    with pytest.raises(AuthenticationBoundaryNotConfiguredError):
        repo_unauth.register_tool_execution(
            tenant_id="tenant_no_auth",
            tool_execution_id="exec_no_auth_1",
            tool_name="wire_transfer",
            arguments={"amount": 100},
            requires_human_approval=True,
        )

    with pytest.raises(AuthenticationBoundaryNotConfiguredError):
        repo_unauth.approve_tool_execution(
            tenant_id="tenant_no_auth",
            tool_execution_id="exec_no_auth_1",
            approval_token="any_token",
        )


@pytest.mark.integration
def test_valid_approval_lifecycle_happy_path(repo: PostgresModelRepository):
    """Full principal-bound approval flow: PENDING_APPROVAL -> PENDING -> EXECUTING -> COMMITTED."""
    tenant_id = "tenant_approval_happy_01"
    exec_id = f"exec_happy_{int(time.time() * 1000)}"
    tool_name = "transfer_funds"
    args = {"amount": 5000.0, "recipient_iban": "DE1234567890"}

    requester_token = mint_test_principal_token(
        principal_id="analyst_alice",
        tenant_id=tenant_id,
        permissions=["tool:execute"],
    )
    approver_token = mint_test_principal_token(
        principal_id="manager_bob",
        tenant_id=tenant_id,
        permissions=["tool:approve"],
        roles=["approver"],
    )

    registered = repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name=tool_name,
        arguments=args,
        requires_human_approval=True,
        request_token=requester_token,
        approval_ttl_sec=300.0,
    )
    assert registered is True

    status, _ = repo.get_tool_execution(tenant_id, exec_id)
    assert status == "PENDING_APPROVAL"

    with pytest.raises(InvalidStateTransitionError) as exc_start:
        repo.start_tool_execution(tenant_id, exec_id)
    assert "requires approval" in str(exc_start.value)

    approval_result = repo.approve_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        approval_token=approver_token,
        expected_tool_name=tool_name,
        expected_arguments=args,
    )
    assert approval_result["status"] == "PENDING"
    assert approval_result["approved_by"] == "manager_bob"
    assert approval_result["auth_method"] == "jwt_hs256"

    started = repo.start_tool_execution(tenant_id, exec_id)
    assert started is True

    repo.commit_tool_execution(tenant_id, exec_id, {"transfer_id": "tx_9988", "status": "CONFIRMED"})
    status_final, res = repo.get_tool_execution(tenant_id, exec_id)
    assert status_final == "COMMITTED"
    assert res["transfer_id"] == "tx_9988"


@pytest.mark.integration
def test_forged_unsigned_and_expired_tokens_rejected(repo: PostgresModelRepository):
    """Negative tests: unsigned (alg=none), wrong signing key, expired token, and raw string fail closed."""
    tenant_id = "tenant_approval_forged_01"
    exec_id = f"exec_forged_{int(time.time() * 1000)}"
    req_token = mint_test_principal_token("alice", tenant_id, ["tool:execute"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name="wire_funds",
        arguments={"amount": 100},
        requires_human_approval=True,
        request_token=req_token,
    )

    # 1. Raw unverified string instead of signed token
    with pytest.raises(InvalidPrincipalTokenError):
        repo.approve_tool_execution(tenant_id, exec_id, approval_token="manager_bob")

    # 2. Unsigned JWT (alg=none)
    unsigned_jwt = jwt.encode(
        {
            "sub": "forged_admin",
            "tenant_id": tenant_id,
            "permissions": ["tool:approve"],
            "iat": int(time.time()),
            "exp": int(time.time() + 60),
            "jti": "fake-jti",
            "iss": "nexus-auth",
            "aud": "nexus-tool-execution",
        },
        key="",
        algorithm="none",
    )
    with pytest.raises(InvalidPrincipalTokenError):
        repo.approve_tool_execution(tenant_id, exec_id, approval_token=unsigned_jwt)

    # 3. Signed with attacker's key
    attacker_key = secrets.token_hex(32)
    forged_jwt = mint_test_principal_token("manager_bob", tenant_id, ["tool:approve"], signing_key=attacker_key)
    with pytest.raises(InvalidPrincipalTokenError):
        repo.approve_tool_execution(tenant_id, exec_id, approval_token=forged_jwt)

    # 4. Expired JWT
    expired_jwt = mint_test_principal_token("manager_bob", tenant_id, ["tool:approve"], ttl_seconds=-10.0)
    with pytest.raises(InvalidPrincipalTokenError):
        repo.approve_tool_execution(tenant_id, exec_id, approval_token=expired_jwt)


@pytest.mark.integration
def test_unauthorized_approver_missing_permission_rejected(repo: PostgresModelRepository):
    """Negative test: authenticated principal lacking 'tool:approve' permission is rejected."""
    tenant_id = "tenant_approval_perm_01"
    exec_id = f"exec_perm_{int(time.time() * 1000)}"
    req_token = mint_test_principal_token("alice", tenant_id, ["tool:execute"])
    unprivileged_token = mint_test_principal_token("viewer_dave", tenant_id, ["tool:execute", "tool:read"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name="wire_funds",
        arguments={"amount": 250},
        requires_human_approval=True,
        request_token=req_token,
    )

    with pytest.raises(InsufficientPrincipalPermissionError):
        repo.approve_tool_execution(tenant_id, exec_id, approval_token=unprivileged_token)

    status, _ = repo.get_tool_execution(tenant_id, exec_id)
    assert status == "PENDING_APPROVAL"


@pytest.mark.integration
def test_unverified_requester_string_rejected_for_human_approval(repo: PostgresModelRepository):
    """Negative test: registering requires_human_approval=True with raw requested_by fails closed."""
    with pytest.raises(UnauthorizedApproverError):
        repo.register_tool_execution(
            tenant_id="tenant_unverified_req",
            tool_execution_id="exec_unverified_req",
            tool_name="wire_funds",
            arguments={"amount": 100},
            requires_human_approval=True,
            requested_by="spoofed_user",
        )


@pytest.mark.integration
def test_separation_of_duties_violation_rejected(repo: PostgresModelRepository):
    """Fails closed if requester attempts self-approval, even when holding 'tool:approve'."""
    tenant_id = "tenant_approval_sod_02"
    exec_id = f"exec_sod_{int(time.time() * 1000)}"
    dual_role_token = mint_test_principal_token(
        principal_id="engineer_charlie",
        tenant_id=tenant_id,
        permissions=["tool:execute", "tool:approve"],
    )

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name="grant_admin_access",
        arguments={"target_user": "rogue_dev"},
        requires_human_approval=True,
        request_token=dual_role_token,
    )

    with pytest.raises(UnauthorizedApproverError) as exc_sod:
        repo.approve_tool_execution(
            tenant_id=tenant_id,
            tool_execution_id=exec_id,
            approval_token=dual_role_token,
        )
    assert "Separation of duties violation" in str(exc_sod.value)

    status, _ = repo.get_tool_execution(tenant_id, exec_id)
    assert status == "PENDING_APPROVAL"


@pytest.mark.integration
def test_expired_approval_fails_closed(repo: PostgresModelRepository):
    """Validates that approval requests past their TTL window transition to EXPIRED and fail closed."""
    tenant_id = "tenant_approval_expire_03"
    exec_id = f"exec_exp_{int(time.time() * 1000)}"
    req_token = mint_test_principal_token("dev_dana", tenant_id, ["tool:execute"])
    appr_token = mint_test_principal_token("lead_edward", tenant_id, ["tool:approve"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name="publish_security_patch",
        arguments={"patch_id": "CVE-2026-0001"},
        requires_human_approval=True,
        request_token=req_token,
        approval_ttl_sec=0.05,
    )

    time.sleep(0.1)

    with pytest.raises(ApprovalExpiredError) as exc_exp:
        repo.approve_tool_execution(tenant_id, exec_id, approval_token=appr_token)
    assert "Approval expired" in str(exc_exp.value)

    status, _ = repo.get_tool_execution(tenant_id, exec_id)
    assert status == "EXPIRED"

    with pytest.raises(InvalidStateTransitionError):
        repo.start_tool_execution(tenant_id, exec_id)


@pytest.mark.integration
def test_approval_replay_rejected(repo: PostgresModelRepository):
    """Validates that once approved, an execution cannot be approved a second time."""
    tenant_id = "tenant_approval_replay_04"
    exec_id = f"exec_replay_{int(time.time() * 1000)}"
    req_token = mint_test_principal_token("trader_frank", tenant_id, ["tool:execute"])
    appr1_token = mint_test_principal_token("manager_grace", tenant_id, ["tool:approve"])
    appr2_token = mint_test_principal_token("manager_helen", tenant_id, ["tool:approve"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name="wire_outbound_settlement",
        arguments={"amount": 25000.0},
        requires_human_approval=True,
        request_token=req_token,
    )

    repo.approve_tool_execution(tenant_id, exec_id, approval_token=appr1_token)

    with pytest.raises(ApprovalReplayError) as exc_replay:
        repo.approve_tool_execution(tenant_id, exec_id, approval_token=appr2_token)
    assert "replay rejected" in str(exc_replay.value)


@pytest.mark.integration
def test_canonical_arguments_and_tool_tamper_detection(repo: PostgresModelRepository):
    """Rejects approval if expected arguments hash or tool name does not match."""
    tenant_id = "tenant_approval_tamper_05"
    exec_id = f"exec_tamper_{int(time.time() * 1000)}"
    tool_name = "modify_routing_table"
    original_args = {"dest": "10.0.0.1", "gw": "192.168.1.1"}
    req_token = mint_test_principal_token("net_admin_ian", tenant_id, ["tool:execute"])
    appr_token = mint_test_principal_token("sec_lead_jane", tenant_id, ["tool:approve"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name=tool_name,
        arguments=original_args,
        requires_human_approval=True,
        request_token=req_token,
    )

    with pytest.raises(ConflictingToolExecutionError) as exc_tool:
        repo.approve_tool_execution(
            tenant_id=tenant_id,
            tool_execution_id=exec_id,
            approval_token=appr_token,
            expected_tool_name="drop_routing_table",
            expected_arguments=original_args,
        )
    assert "tool name mismatch" in str(exc_tool.value)

    tampered_args = {"dest": "10.0.0.99", "gw": "192.168.1.1"}
    with pytest.raises(ConflictingToolExecutionError) as exc_args:
        repo.approve_tool_execution(
            tenant_id=tenant_id,
            tool_execution_id=exec_id,
            approval_token=appr_token,
            expected_tool_name=tool_name,
            expected_arguments=tampered_args,
        )
    assert "arguments mismatch" in str(exc_args.value)


@pytest.mark.integration
def test_concurrent_approval_consumption_race(repo: PostgresModelRepository):
    """Under concurrent approval requests from multiple authenticated approvers, exactly one succeeds."""
    tenant_id = "tenant_approval_race_06"
    exec_id = f"exec_race_{int(time.time() * 1000)}"
    req_token = mint_test_principal_token("quants_kevin", tenant_id, ["tool:execute"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_id,
        tool_name="execute_portfolio_rebalance",
        arguments={"portfolio_id": "port_alpha"},
        requires_human_approval=True,
        request_token=req_token,
    )

    approver_tokens = [
        mint_test_principal_token(f"approver_{i}", tenant_id, ["tool:approve"])
        for i in range(5)
    ]
    successes = 0
    replay_errors = 0

    def try_approve(tok: str):
        repo_thread = PostgresModelRepository(get_runtime_db_url(), master_kek=TEST_MASTER_KEK)
        return repo_thread.approve_tool_execution(
            tenant_id=tenant_id,
            tool_execution_id=exec_id,
            approval_token=tok,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(try_approve, tok) for tok in approver_tokens]
        for f in concurrent.futures.as_completed(futures):
            try:
                res = f.result()
                if res["status"] == "PENDING":
                    successes += 1
            except ApprovalReplayError:
                replay_errors += 1

    assert successes == 1
    assert replay_errors == 4


@pytest.mark.integration
def test_rejection_and_cancellation_lifecycles(repo: PostgresModelRepository):
    """Validates principal-bound transition to REJECTED and CANCELLED states."""
    tenant_id = "tenant_approval_reject_07"

    exec_reject = f"exec_rej_{int(time.time() * 1000)}"
    req1_token = mint_test_principal_token("support_laura", tenant_id, ["tool:execute"])
    rev_token = mint_test_principal_token("finance_mike", tenant_id, ["tool:approve"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_reject,
        tool_name="issue_refund",
        arguments={"amount": 999.0},
        requires_human_approval=True,
        request_token=req1_token,
    )
    repo.reject_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_reject,
        approval_token=rev_token,
        reason="Exceeds maximum allowable refund threshold.",
    )
    status_rej, _ = repo.get_tool_execution(tenant_id, exec_reject)
    assert status_rej == "REJECTED"

    with pytest.raises(InvalidStateTransitionError):
        repo.approve_tool_execution(tenant_id, exec_reject, approval_token=rev_token)
    with pytest.raises(InvalidStateTransitionError):
        repo.start_tool_execution(tenant_id, exec_reject)

    exec_cancel = f"exec_canc_{int(time.time() * 1000)}"
    req2_token = mint_test_principal_token("marketing_nancy", tenant_id, ["tool:execute"])
    other_user_token = mint_test_principal_token("unrelated_user", tenant_id, ["tool:execute"])

    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_cancel,
        tool_name="batch_email_customers",
        arguments={"template": "promo_spring"},
        requires_human_approval=True,
        request_token=req2_token,
    )

    # Unrelated user without tool:cancel cannot cancel Nancy's execution
    with pytest.raises(UnauthorizedApproverError):
        repo.cancel_tool_execution(tenant_id, exec_cancel, caller_token=other_user_token)

    # Original requester can cancel own request
    repo.cancel_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=exec_cancel,
        caller_token=req2_token,
        reason="Campaign postponed to next quarter.",
    )
    status_canc, _ = repo.get_tool_execution(tenant_id, exec_cancel)
    assert status_canc == "CANCELLED"

    with pytest.raises(InvalidStateTransitionError):
        repo.start_tool_execution(tenant_id, exec_cancel)


@pytest.mark.integration
def test_cross_tenant_approval_isolation_under_rls(repo: PostgresModelRepository):
    """Validates Tenant B approvers cannot approve Tenant A executions (both token scope & RLS block)."""
    tenant_a = "tenant_approval_iso_a"
    tenant_b = "tenant_approval_iso_b"
    exec_id = f"exec_iso_{int(time.time() * 1000)}"
    req_a_token = mint_test_principal_token("operator_oscar", tenant_a, ["tool:execute"])
    appr_b_token = mint_test_principal_token("intruder_pat", tenant_b, ["tool:approve"])

    repo.register_tool_execution(
        tenant_id=tenant_a,
        tool_execution_id=exec_id,
        tool_name="nuclear_shutdown",
        arguments={"core": 1},
        requires_human_approval=True,
        request_token=req_a_token,
    )

    # Tenant B cannot view Tenant A's execution under RLS
    assert repo.get_tool_execution(tenant_b, exec_id) is None

    # Tenant B token rejected when claiming tenant_a
    with pytest.raises(CrossTenantPrincipalError):
        repo.approve_tool_execution(
            tenant_id=tenant_a,
            tool_execution_id=exec_id,
            approval_token=appr_b_token,
        )

    # Tenant B token against tenant_b fails under RLS (record invisible)
    with pytest.raises(ModelPersistenceError) as exc_cross:
        repo.approve_tool_execution(
            tenant_id=tenant_b,
            tool_execution_id=exec_id,
            approval_token=appr_b_token,
        )
    assert "does not exist for tenant" in str(exc_cross.value)

    status_a, _ = repo.get_tool_execution(tenant_a, exec_id)
    assert status_a == "PENDING_APPROVAL"

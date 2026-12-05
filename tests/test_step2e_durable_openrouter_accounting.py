"""
Stage 2 — Step 2E: Durable OpenRouter Reservation Accounting Tests
Runs against an isolated PostgreSQL test database (`nexus_step2e_test`),
never touching the running `nexus_telephony` environment.
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict

import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.model_manager import (
    ChatRequest,
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
)
from src.core.model_persistence import (
    InvalidStateTransitionError,
    ModelPersistenceError,
    PostgresModelRepository,
)
from src.core.schema_migrations import apply_schema_migrations
from src.voice_engine.openrouter_accounting import OpenRouterBudgetPolicy
from src.core.pricing_catalogue import PricingCatalogue
from src.voice_engine.qualification_guardrails import (
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    register_gpt62_astra_pro_model,
)


TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"


@pytest.fixture(scope="module")
def isolated_step2e_db():
    """Create and migrate an isolated test database for Step 2E."""
    with psycopg.connect(ADMIN_CONN_BASE, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid();
                """,
                (TEST_DB_NAME,),
            )
            cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME};")
            cur.execute(f"CREATE DATABASE {TEST_DB_NAME} OWNER nexus_admin;")

    apply_schema_migrations(ADMIN_TEST_DB_URL)

    yield {
        "admin_url": ADMIN_TEST_DB_URL,
        "app_url": APP_TEST_DB_URL,
        "maint_url": MAINT_TEST_DB_URL,
    }

    with psycopg.connect(ADMIN_CONN_BASE, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid();
                """,
                (TEST_DB_NAME,),
            )
            cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME};")


def _make_repo(db_urls: Dict[str, str]) -> PostgresModelRepository:
    os.environ["NEXUS_MASTER_KEK"] = "0123456789abcdef0123456789abcdef"
    os.environ["NEXUS_KMS_BACKEND"] = "local_dev"
    return PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=b"0123456789abcdef0123456789abcdef",
        use_pool=False,
    )


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def test_1_process_restart_persists_and_reconciles_unknown(isolated_step2e_db):
    """
    Simulate an interrupted OpenRouter execution in ModelManager -> UNKNOWN persisted
    before returning control -> new PostgresModelRepository (post-restart) observes
    the UNKNOWN reservation, holds its spend, and reconciles it.
    """
    repo1 = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-restart")
    req_id = _uid("req-restart")

    class _InterruptingAdapter:
        http_transport = object()

        async def execute_chat(self, request, model_meta, credential):
            raise RuntimeError("Simulated socket drop mid-response")

    pc = PricingCatalogue()
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(
            max_spend_usd=5.0,
            max_requests=20,
            max_prompts=20,
            max_request_cost_usd=0.50,
            allow_live_execution=False,
        )
    )
    policy = OpenRouterBudgetPolicy(max_request_cost_usd=0.50)

    mgr = ModelManager(
        persistence=repo1,
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=pc,
        guardrail_controller=ctrl,
        budget_policy=policy,
    )
    register_gpt62_astra_pro_model(mgr, pc)
    mgr.set_tenant_credential(tenant_id, "openrouter", "or-fake-test-key")
    mgr.set_tenant_credential_mode(tenant_id, "TENANT")
    mgr.set_tenant_allowed_credential_modes(tenant_id, {"TENANT"})
    mgr.set_tenant_allowlist(tenant_id, {"openai/gpt-6.2-astra-pro"})
    mgr.set_tenant_quota_usd(tenant_id, 5.0)
    mgr.register_adapter(ProviderType.OPENROUTER, _InterruptingAdapter())

    req = ChatRequest(
        tenant_id=tenant_id,
        session_id="sess-restart-01",
        request_id=req_id,
        model_id="openai/gpt-6.2-astra-pro",
        credential_mode="TENANT",
        messages=[{"role": "user", "content": "Hello"}],
        max_tokens=64,
        budget_policy=policy,
    )

    import asyncio

    with pytest.raises(RuntimeError, match="Simulated socket drop"):
        asyncio.run(mgr.execute_chat_with_fallback(req))

    # Simulate process restart with a brand-new repository instance
    repo2 = _make_repo(isolated_step2e_db)
    persisted = repo2.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_id)
    assert persisted is not None
    assert persisted["status"] == "UNKNOWN"
    assert persisted["reserved_amount_usd"] > 0.0
    assert repo2.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(
        persisted["reserved_amount_usd"]
    )

    reconciled = repo2.reconcile_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        operator_id="ops-admin-1",
        confirmed_cost_usd=0.00042,
        reason="Confirmed via OpenRouter billing export",
    )
    assert reconciled["status"] == "RECONCILED_CONFIRMED"
    assert reconciled["confirmed_cost_usd"] == pytest.approx(0.00042)
    assert repo2.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(0.0)
    assert repo2.get_openrouter_total_spend_usd(tenant_id=tenant_id) == pytest.approx(0.00042)


def test_2_concurrent_settlement_is_row_locked_and_idempotent(isolated_step2e_db):
    repo_a = _make_repo(isolated_step2e_db)
    repo_b = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-conc-settle")
    req_id = _uid("req-conc-settle")

    repo_a.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-1",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.05,
    )

    def _settle(r: PostgresModelRepository):
        return r.settle_openrouter_budget_reservation(
            tenant_id=tenant_id,
            request_id=req_id,
            target_status="SETTLED",
            confirmed_cost_usd=0.012,
            settlement_reason="SETTLED",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_settle, repo_a)
        f2 = pool.submit(_settle, repo_b)
        res1, res2 = f1.result(), f2.result()

    assert res1["status"] == "SETTLED"
    assert res2["status"] == "SETTLED"
    replays = [res1["idempotent_replay"], res2["idempotent_replay"]]
    assert sorted(replays) == [False, True]

    audit = repo_a.list_openrouter_budget_audit_log(tenant_id=tenant_id, request_id=req_id)
    assert [e["event_type"] for e in audit] == ["RESERVED", "SETTLED"]


def test_3_concurrent_reconciliation_is_row_locked_and_idempotent(isolated_step2e_db):
    repo_a = _make_repo(isolated_step2e_db)
    repo_b = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-conc-rec")
    req_id = _uid("req-conc-rec")

    repo_a.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-2",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.08,
    )
    repo_a.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="UNKNOWN",
        settlement_reason="Timeout",
    )

    def _reconcile(r: PostgresModelRepository, op: str):
        return r.reconcile_openrouter_budget_reservation(
            tenant_id=tenant_id,
            request_id=req_id,
            operator_id=op,
            confirmed_cost_usd=0.021,
            reason="Concurrent reconcile",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_reconcile, repo_a, "op-1")
        f2 = pool.submit(_reconcile, repo_b, "op-2")
        res1, res2 = f1.result(), f2.result()

    assert res1["status"] == "RECONCILED_CONFIRMED"
    assert res2["status"] == "RECONCILED_CONFIRMED"
    assert sorted([res1["idempotent_replay"], res2["idempotent_replay"]]) == [False, True]

    audit = repo_a.list_openrouter_budget_audit_log(tenant_id=tenant_id, request_id=req_id)
    assert [e["event_type"] for e in audit] == ["RESERVED", "UNKNOWN", "RECONCILED_CONFIRMED"]


def test_4_duplicate_settlement_is_idempotent(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-dup-settle")
    req_id = _uid("req-dup-settle")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-3",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.04,
    )
    first = repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="SETTLED",
        confirmed_cost_usd=0.011,
    )
    second = repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="SETTLED",
        confirmed_cost_usd=0.099,
    )
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert second["confirmed_cost_usd"] == pytest.approx(0.011)


def test_5_duplicate_reconciliation_is_idempotent(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-dup-rec")
    req_id = _uid("req-dup-rec")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-4",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.06,
    )
    repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="UNKNOWN",
    )
    first = repo.reconcile_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        operator_id="op-a",
        authoritative_zero_usage=True,
        reason="Verified zero",
    )
    second = repo.reconcile_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        operator_id="op-b",
        confirmed_cost_usd=0.05,
        reason="Duplicate call",
    )
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert second["status"] == "RECONCILED_ZERO"
    assert second["confirmed_cost_usd"] == pytest.approx(0.0)


def test_6_cross_tenant_rls_isolation(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_a = _uid("tenant-a")
    tenant_b = _uid("tenant-b")
    req_id = _uid("req-rls")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_a,
        session_id="sess-rls",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.03,
    )
    repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_a,
        request_id=req_id,
        target_status="UNKNOWN",
    )

    assert repo.get_openrouter_budget_reservation(tenant_id=tenant_b, request_id=req_id) is None
    assert repo.list_openrouter_budget_reservations(tenant_id=tenant_b) == []
    assert repo.list_openrouter_budget_audit_log(tenant_id=tenant_b, request_id=req_id) == []

    with pytest.raises(ModelPersistenceError):
        repo.reconcile_openrouter_budget_reservation(
            tenant_id=tenant_b,
            request_id=req_id,
            operator_id="attacker",
            authoritative_zero_usage=True,
        )

    still_unknown = repo.get_openrouter_budget_reservation(tenant_id=tenant_a, request_id=req_id)
    assert still_unknown is not None and still_unknown["status"] == "UNKNOWN"


def test_7_expiry_never_releases_unknown_reservations(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-expiry")
    req_reserved = _uid("req-exp-res")
    req_unknown = _uid("req-exp-unk")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-exp",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_reserved,
        reserved_amount_usd=0.02,
        ttl_sec=1.0,
    )
    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-exp",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_unknown,
        reserved_amount_usd=0.07,
        ttl_sec=1.0,
    )
    repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_unknown,
        target_status="UNKNOWN",
    )

    future_ts = time.time() + 3600.0
    exp_result = repo.expire_non_ambiguous_openrouter_reservations(
        tenant_id=None,
        now_ts=future_ts,
    )
    assert req_reserved in exp_result["expired_request_ids"]
    assert req_unknown not in exp_result["expired_request_ids"]

    res_row = repo.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_reserved)
    unk_row = repo.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_unknown)
    assert res_row["status"] == "EXPIRED"
    assert unk_row["status"] == "UNKNOWN"
    assert repo.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(0.07)


def test_8_authoritative_zero_usage_reconciliation(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-zero")
    req_id = _uid("req-zero")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-zero",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.05,
    )
    repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="UNKNOWN",
    )
    rec = repo.reconcile_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        operator_id="ops-zero",
        authoritative_zero_usage=True,
        reason="Provider confirmed request never reached inference",
    )
    assert rec["status"] == "RECONCILED_ZERO"
    assert rec["confirmed_cost_usd"] == pytest.approx(0.0)
    assert repo.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(0.0)


def test_9_confirmed_cost_reconciliation(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-cost")
    req_id = _uid("req-cost")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-cost",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.05,
    )
    repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="UNKNOWN",
    )
    rec = repo.reconcile_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        operator_id="ops-cost",
        confirmed_cost_usd=0.0123,
        reason="Matched invoice",
    )
    assert rec["status"] == "RECONCILED_CONFIRMED"
    assert rec["confirmed_cost_usd"] == pytest.approx(0.0123)
    assert repo.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(0.0)
    assert repo.get_openrouter_total_spend_usd(tenant_id=tenant_id) == pytest.approx(0.0123)


def test_10_malformed_evidence_rejected_and_audited(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-malformed")
    req_id = _uid("req-malformed")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-mal",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.05,
    )
    repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="UNKNOWN",
    )

    for kwargs in (
        {},
        {"confirmed_cost_usd": -0.01},
        {"confirmed_cost_usd": float("nan")},
        {"authoritative_zero_usage": True, "confirmed_cost_usd": 0.01},
    ):
        with pytest.raises(ValueError):
            repo.reconcile_openrouter_budget_reservation(
                tenant_id=tenant_id,
                request_id=req_id,
                operator_id="ops-mal",
                reason="bad evidence",
                **kwargs,
            )

    row = repo.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_id)
    assert row["status"] == "UNKNOWN"
    audit = repo.list_openrouter_budget_audit_log(tenant_id=tenant_id, request_id=req_id)
    rejected = [e for e in audit if e["event_type"] == "RECONCILE_REJECTED"]
    assert len(rejected) == 4


def test_11_database_transaction_rollback_leaves_state_consistent(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-rollback")
    req_id = _uid("req-rollback")

    with pytest.raises(RuntimeError, match="Simulated DB failure"):
        with repo.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                INSERT INTO openrouter_budget_reservations (
                    reservation_id, tenant_id, session_id, provider, model_id,
                    credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                    currency, status, pricing_tier, settlement_reason, raw_usage_json,
                    reconciled_by, reconciled_at, expires_at, created_at, updated_at
                ) VALUES (
                    %s, %s, 'sess-rb', 'openrouter', 'openai/gpt-4o-mini',
                    'PLATFORM', %s, 0.05, NULL,
                    'USD', 'RESERVED', NULL, NULL, NULL,
                    NULL, NULL, %s, %s, %s
                );
                """,
                (_uid("res"), tenant_id, req_id, time.time() + 60, time.time(), time.time()),
            )
            raise RuntimeError("Simulated DB failure before commit")

    assert repo.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_id) is None
    assert repo.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(0.0)


def test_12_audit_log_is_append_only(isolated_step2e_db):
    repo = _make_repo(isolated_step2e_db)
    tenant_id = _uid("tenant-audit-immut")
    req_id = _uid("req-audit-immut")

    repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-aud",
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        credential_mode="PLATFORM",
        request_id=req_id,
        reserved_amount_usd=0.05,
    )

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with repo.tenant_context(tenant_id) as cur:
            cur.execute(
                "UPDATE openrouter_budget_audit_log SET event_type = 'TAMPERED' WHERE request_id = %s;",
                (req_id,),
            )

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with repo.tenant_context(tenant_id) as cur:
            cur.execute(
                "DELETE FROM openrouter_budget_audit_log WHERE request_id = %s;",
                (req_id,),
            )

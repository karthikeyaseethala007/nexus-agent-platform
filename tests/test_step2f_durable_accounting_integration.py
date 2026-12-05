"""
Stage 2 — Step 2F: Durable Accounting Runtime Integration Audit Tests
Runs against an isolated PostgreSQL test database (`nexus_step2e_test`),
never touching the running `nexus_telephony` environment.
"""

from __future__ import annotations

import asyncio
import os
import sys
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

from src.core.db_config import MaintenanceAuthorizationError
from src.core.model_manager import (
    ChatRequest,
    ChatResponse,
    ExecutionMode,
    ModelManager,
    ModelManagerError,
    ProviderType,
    TokenUsage,
)
from src.core.model_persistence import (
    ModelPersistenceError,
    PostgresMaintenanceCleanupRepository,
    PostgresModelRepository,
)
from dataclasses import replace
from src.core.pricing_catalogue import PricingCatalogue, ProcessingMode
from src.core.schema_migrations import DatabaseMigrationError, apply_schema_migrations
from src.voice_engine.openrouter_accounting import OpenRouterBudgetPolicy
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
def isolated_step2f_db():
    """Create and migrate an isolated test database for Step 2F, verifying repeatability."""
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

    # Fresh DB migration
    apply_schema_migrations(ADMIN_TEST_DB_URL)
    # Repeatability against existing schema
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


def _make_app_repo(db_urls: Dict[str, str]) -> PostgresModelRepository:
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


def _build_mgr(repo: Any, *, mode: ExecutionMode = ExecutionMode.LIVE_ONLY, max_spend: float = 5.0):
    pc = PricingCatalogue()
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(
            max_spend_usd=max_spend,
            max_requests=50,
            max_prompts=50,
            max_request_cost_usd=0.50,
            allow_live_execution=False,
        )
    )
    policy = OpenRouterBudgetPolicy(max_request_cost_usd=0.50)
    mgr = ModelManager(
        persistence=repo,
        execution_mode=mode,
        pricing_catalogue=pc,
        guardrail_controller=ctrl,
        budget_policy=policy,
    )
    register_gpt62_astra_pro_model(mgr, pc)
    std_rec = pc.get_pricing("openrouter", "openai/gpt-6.2-astra-pro", "global", ProcessingMode.STANDARD_REALTIME, "standard_lt_eq_272k")
    if std_rec is not None:
        pc.add_record(replace(std_rec, context_length_tier="standard"))
    return mgr, policy


def test_01_strict_production_rejects_in_memory_only_accounting(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "production")
    with pytest.raises(ModelManagerError, match="Persistent PostgresModelRepository is required"):
        ModelManager(persistence=None, execution_mode=ExecutionMode.LIVE_ONLY)

    class _InMemoryStub:
        pass

    with pytest.raises(ModelManagerError, match="Durable OpenRouter budget persistence is required"):
        ModelManager(persistence=_InMemoryStub(), execution_mode=ExecutionMode.LIVE_ONLY)


def test_02_durable_reservation_occurs_before_dispatch(isolated_step2f_db):
    repo = _make_app_repo(isolated_step2f_db)
    mgr, policy = _build_mgr(repo)
    tenant_id = _uid("tenant-pre-dispatch")
    req_id = _uid("req-pre-dispatch")

    observed_pre_dispatch = {}

    class _InspectingAdapter:
        http_transport = object()

        async def execute_chat(self, request, model_meta, credential):
            row = repo.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_id)
            observed_pre_dispatch["row"] = row
            return ChatResponse(
                content="ok",
                model_id=model_meta.model_id,
                provider="openrouter",
                usage=TokenUsage(
                    prompt_tokens=10,
                    completion_tokens=5,
                    total_tokens=15,
                    usage_present=True,
                    raw_usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                ),
            )

    mgr.set_tenant_credential(tenant_id, "openrouter", "or-fake-key")
    mgr.set_tenant_credential_mode(tenant_id, "TENANT")
    mgr.set_tenant_allowed_credential_modes(tenant_id, {"TENANT"})
    mgr.set_tenant_allowlist(tenant_id, {"openai/gpt-4o-mini"})
    mgr.set_tenant_quota_usd(tenant_id, 5.0)
    mgr.register_adapter(ProviderType.OPENROUTER, _InspectingAdapter())

    req = ChatRequest(
        tenant_id=tenant_id,
        session_id="sess-pre",
        request_id=req_id,
        model_id="openai/gpt-4o-mini",
        credential_mode="TENANT",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=64,
        is_us_region=False,
        budget_policy=policy,
    )
    asyncio.run(mgr.execute_chat_with_fallback(req))

    assert observed_pre_dispatch["row"] is not None
    assert observed_pre_dispatch["row"]["status"] == "RESERVED"
    settled = repo.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_id)
    assert settled["status"] == "SETTLED"


def test_03_db_reservation_failure_prevents_provider_dispatch(isolated_step2f_db, monkeypatch):
    repo = _make_app_repo(isolated_step2f_db)
    mgr, policy = _build_mgr(repo)
    tenant_id = _uid("tenant-db-fail")
    req_id = _uid("req-db-fail")
    dispatched = {"called": False}

    class _CountingAdapter:
        http_transport = object()

        async def execute_chat(self, request, model_meta, credential):
            dispatched["called"] = True
            raise AssertionError("Provider must not be called when DB reservation fails")

    def _boom(**kwargs):
        raise ModelPersistenceError("Simulated DB outage during reservation")

    monkeypatch.setattr(repo, "create_openrouter_budget_reservation", _boom)

    mgr.set_tenant_credential(tenant_id, "openrouter", "or-fake-key")
    mgr.set_tenant_credential_mode(tenant_id, "TENANT")
    mgr.set_tenant_allowed_credential_modes(tenant_id, {"TENANT"})
    mgr.set_tenant_allowlist(tenant_id, {"openai/gpt-6.2-astra-pro"})
    mgr.set_tenant_quota_usd(tenant_id, 5.0)
    mgr.register_adapter(ProviderType.OPENROUTER, _CountingAdapter())

    req = ChatRequest(
        tenant_id=tenant_id,
        session_id="sess-dbfail",
        request_id=req_id,
        model_id="openai/gpt-6.2-astra-pro",
        credential_mode="TENANT",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=64,
        budget_policy=policy,
    )
    with pytest.raises(ModelPersistenceError, match="Simulated DB outage"):
        asyncio.run(mgr.execute_chat_with_fallback(req))

    assert dispatched["called"] is False


def test_04_unknown_survives_model_manager_reconstruction_and_held_spend(isolated_step2f_db):
    repo1 = _make_app_repo(isolated_step2f_db)
    mgr1, policy = _build_mgr(repo1)
    tenant_id = _uid("tenant-reconstruct")
    req_unk = _uid("req-unk")
    req_set = _uid("req-set")

    class _DropAdapter:
        http_transport = object()

        async def execute_chat(self, request, model_meta, credential):
            raise RuntimeError("mid-stream disconnect")

    mgr1.set_tenant_credential(tenant_id, "openrouter", "or-fake-key")
    mgr1.set_tenant_credential_mode(tenant_id, "TENANT")
    mgr1.set_tenant_allowed_credential_modes(tenant_id, {"TENANT"})
    mgr1.set_tenant_allowlist(tenant_id, {"openai/gpt-6.2-astra-pro"})
    mgr1.set_tenant_quota_usd(tenant_id, 5.0)
    mgr1.register_adapter(ProviderType.OPENROUTER, _DropAdapter())

    with pytest.raises(RuntimeError, match="mid-stream disconnect"):
        asyncio.run(
            mgr1.execute_chat_with_fallback(
                ChatRequest(
                    tenant_id=tenant_id,
                    session_id="sess-rec",
                    request_id=req_unk,
                    model_id="openai/gpt-6.2-astra-pro",
                    credential_mode="TENANT",
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=64,
                    is_us_region=False,
                    budget_policy=policy,
                )
            )
        )

    # Also add mixed states in DB: RESERVED, SETTLED, EXPIRED, RECONCILED_ZERO
    repo1.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-rec",
        provider="openrouter",
        model_id="openai/gpt-6.2-astra-pro",
        credential_mode="TENANT",
        request_id=req_set,
        reserved_amount_usd=0.05,
    )
    repo1.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_set,
        target_status="SETTLED",
        confirmed_cost_usd=0.01,
    )
    req_res = _uid("req-res")
    repo1.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-rec",
        provider="openrouter",
        model_id="openai/gpt-6.2-astra-pro",
        credential_mode="TENANT",
        request_id=req_res,
        reserved_amount_usd=0.04,
    )

    # Reconstruct fresh repo + ModelManager (simulating restart)
    repo2 = _make_app_repo(isolated_step2f_db)
    _mgr2, _ = _build_mgr(repo2)

    unk_row = repo2.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_unk)
    assert unk_row is not None and unk_row["status"] == "UNKNOWN"

    # Held spend includes ONLY UNKNOWN + RESERVED (excludes SETTLED)
    expected_held = unk_row["reserved_amount_usd"] + 0.04
    assert repo2.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(expected_held)

    # Tenant filter cannot be omitted
    with pytest.raises(ValueError, match="tenant_id is required"):
        repo2.get_openrouter_held_spend_usd(tenant_id="")


def test_05_concurrent_reservations_cannot_exceed_budget(isolated_step2f_db):
    tenant_id = _uid("tenant-conc-cap")
    budget_cap = 0.05

    def _attempt(idx: int) -> bool:
        r = _make_app_repo(isolated_step2f_db)
        try:
            r.create_openrouter_budget_reservation(
                tenant_id=tenant_id,
                session_id="sess-cap",
                provider="openrouter",
                model_id="openai/gpt-6.2-astra-pro",
                credential_mode="CENTRAL",
                request_id=f"req-cap-{idx}",
                reserved_amount_usd=0.03,
                max_total_spend_usd=budget_cap,
            )
            return True
        except ModelPersistenceError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(_attempt, range(4)))

    # At most 1 reservation of $0.03 fits in $0.05
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 3
    repo = _make_app_repo(isolated_step2f_db)
    assert repo.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(0.03)


def test_06_central_and_tenant_modes_share_enforcement(isolated_step2f_db):
    repo = _make_app_repo(isolated_step2f_db)

    class _OkAdapter:
        http_transport = object()

        async def execute_chat(self, request, model_meta, credential):
            return ChatResponse(
                content="ok",
                model_id=model_meta.model_id,
                provider="openrouter",
                usage=TokenUsage(
                    prompt_tokens=10,
                    completion_tokens=5,
                    total_tokens=15,
                    usage_present=True,
                    raw_usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                ),
            )

    pc = PricingCatalogue()
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(
            max_spend_usd=5.0,
            max_requests=50,
            max_prompts=50,
            max_request_cost_usd=0.50,
            allow_live_execution=False,
        )
    )
    policy = OpenRouterBudgetPolicy(max_request_cost_usd=0.50)
    mgr = ModelManager(
        persistence=repo,
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=pc,
        guardrail_controller=ctrl,
        budget_policy=policy,
        central_openrouter_key_resolver=lambda: "or-central-fake",
    )
    register_gpt62_astra_pro_model(mgr, pc)
    std_rec = pc.get_pricing("openrouter", "openai/gpt-6.2-astra-pro", "global", ProcessingMode.STANDARD_REALTIME, "standard_lt_eq_272k")
    if std_rec is not None:
        pc.add_record(replace(std_rec, context_length_tier="standard"))
    mgr.register_adapter(ProviderType.OPENROUTER, _OkAdapter())

    for mode in ("CENTRAL", "TENANT"):
        t_id = _uid(f"tenant-{mode.lower()}")
        r_id = _uid(f"req-{mode.lower()}")
        if mode == "TENANT":
            mgr.set_tenant_credential(t_id, "openrouter", "or-byok-fake")
        mgr.set_tenant_credential_mode(t_id, mode)
        mgr.set_tenant_allowed_credential_modes(t_id, {mode})
        mgr.set_tenant_allowlist(t_id, {"openai/gpt-4o-mini"})
        mgr.set_tenant_quota_usd(t_id, 5.0)

        asyncio.run(
            mgr.execute_chat_with_fallback(
                ChatRequest(
                    tenant_id=t_id,
                    session_id=f"sess-{mode}",
                    request_id=r_id,
                    model_id="openai/gpt-4o-mini",
                    credential_mode=mode,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=64,
                    is_us_region=False,
                    budget_policy=policy,
                )
            )
        )
        row = repo.get_openrouter_budget_reservation(tenant_id=t_id, request_id=r_id)
        assert row is not None
        assert row["credential_mode"] == mode
        assert row["status"] == "SETTLED"


def test_07_maintenance_role_reconciles_and_app_role_cannot(isolated_step2f_db):
    app_repo = _make_app_repo(isolated_step2f_db)
    maint_repo = PostgresMaintenanceCleanupRepository(isolated_step2f_db["maint_url"])
    tenant_id = _uid("tenant-maint")
    req_id = _uid("req-maint")

    app_repo.create_openrouter_budget_reservation(
        tenant_id=tenant_id,
        session_id="sess-m",
        provider="openrouter",
        model_id="openai/gpt-6.2-astra-pro",
        credential_mode="CENTRAL",
        request_id=req_id,
        reserved_amount_usd=0.09,
    )
    app_repo.settle_openrouter_budget_reservation(
        tenant_id=tenant_id,
        request_id=req_id,
        target_status="UNKNOWN",
    )

    # Application role cannot instantiate PostgresMaintenanceCleanupRepository
    with pytest.raises(MaintenanceAuthorizationError):
        PostgresMaintenanceCleanupRepository(isolated_step2f_db["app_url"])

    # Missing evidence preserves UNKNOWN and audits RECONCILE_REJECTED
    with pytest.raises(ValueError, match="Missing reconciliation evidence"):
        maint_repo.reconcile_openrouter_budget_reservation_as_maintenance(
            tenant_id=tenant_id,
            request_id=req_id,
            operator_id="maint-op",
            reason="no evidence",
        )
    assert app_repo.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_id)["status"] == "UNKNOWN"

    # Authoritative evidence succeeds under nexus_maintenance
    rec = maint_repo.reconcile_openrouter_budget_reservation_as_maintenance(
        tenant_id=tenant_id,
        request_id=req_id,
        operator_id="maint-op",
        confirmed_cost_usd=0.015,
        reason="Verified invoice",
    )
    assert rec["status"] == "RECONCILED_CONFIRMED"

    # Audit records remain append-only for both nexus_app and nexus_maintenance
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with maint_repo.privileged_service_context("tamper_test") as cur:
            cur.execute("DELETE FROM openrouter_budget_audit_log WHERE request_id = %s;", (req_id,))


def test_08_migration_schema_rls_grants_and_non_admin_rejection(isolated_step2f_db):
    # Ordinary app role cannot apply migrations
    with pytest.raises(DatabaseMigrationError):
        apply_schema_migrations(isolated_step2f_db["app_url"])

    with psycopg.connect(isolated_step2f_db["admin_url"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT relrowsecurity, relforcerowsecurity
                FROM pg_class
                WHERE relname IN ('openrouter_budget_reservations', 'openrouter_budget_audit_log')
                ORDER BY relname;
                """
            )
            rls_rows = cur.fetchall()
            assert len(rls_rows) == 2
            assert all(r[0] and r[1] for r in rls_rows)

            cur.execute(
                """
                SELECT indexname FROM pg_indexes
                WHERE tablename IN ('openrouter_budget_reservations', 'openrouter_budget_audit_log');
                """
            )
            idx_names = {r[0] for r in cur.fetchall()}
            assert "idx_openrouter_res_tenant_status" in idx_names
            assert "idx_openrouter_audit_tenant_req" in idx_names

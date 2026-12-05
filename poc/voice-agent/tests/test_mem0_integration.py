"""Stage 3H.6 — Mem0 Persistent Agent Memory Integration Tests."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.agent_workspace import AgentMemoryStore
from src.core.conversational_execution import ConversationalExecutionEngine, PlanStatus, StepType
from src.core.mem0_adapter import Mem0Adapter
from tests.test_stage3h4_real_agent_execution import (
    _RealRuntimeRepo,
    _StubExternalLLMAdapter,
    _build_real_model_manager,
)


def test_mem0_crud_scopes_dedup_conflicts_secrets_and_isolation() -> None:
    repo = _RealRuntimeRepo()
    repo.put_agent("tenant_a", "scope_user")
    repo.put_agent("tenant_a", "scope_tenant")
    repo.put_agent("tenant_a", "ag_1")
    repo.put_agent("tenant_b", "scope_user")
    repo.put_agent("tenant_b", "ag_1")

    mem_store = AgentMemoryStore(model_repo=repo)
    mem0 = Mem0Adapter(memory_store=mem_store)
    assert mem0.get_memory_health()["provider"] == "nexus_agent_memory_store"

    # 1. Create across user, session, agent, tenant scopes
    r1 = mem0.add_memory(tenant_id="tenant_a", scope="user", user_id="u_a", content="User prefers dark mode and concise answers")
    assert r1["status"] == "stored"
    mid1 = r1["memory_id"]

    # Duplicate content deduplicated
    r_dup = mem0.add_memory(tenant_id="tenant_a", scope="user", user_id="u_a", content="User prefers dark mode and concise answers")
    assert r_dup["status"] == "deduplicated"
    assert r_dup["memory_id"] == mid1

    # Conflicting update via conflict_key replaces cleanly
    r_c1 = mem0.add_memory(tenant_id="tenant_a", scope="agent", agent_id="ag_1", content="Target region is US-East", conflict_key="region")
    r_c2 = mem0.add_memory(tenant_id="tenant_a", scope="agent", agent_id="ag_1", content="Target region is EU-West", conflict_key="region")
    assert r_c2["status"] == "updated"
    assert r_c2["memory_id"] == r_c1["memory_id"]

    mem0.add_memory(tenant_id="tenant_a", scope="session", agent_id="ag_1", session_id="s_1", content="Current session is preparing launch video")
    mem0.add_memory(tenant_id="tenant_a", scope="tenant", content="Company brand color is cobalt blue")

    # 2. Sensitive data excluded
    sec = mem0.add_memory(tenant_id="tenant_a", scope="user", user_id="u_a", content="My key is sk-live-secret1234567890")
    assert sec["status"] == "rejected"
    assert sec["reason"] == "sensitive_data_excluded"

    # 3. Semantic/ranked search & cross-tenant / cross-user isolation
    hits = mem0.search_memory(tenant_id="tenant_a", query="dark mode", scopes=("user", "agent", "session", "tenant"), user_id="u_a", agent_id="ag_1", session_id="s_1")
    assert len(hits) >= 1 and "dark mode" in hits[0]["content"]

    assert mem0.search_memory(tenant_id="tenant_b", query="dark mode", scopes=("user",), user_id="u_a") == []
    assert mem0.search_memory(tenant_id="tenant_a", query="dark mode", scopes=("user",), user_id="u_other") == []

    # 4. Update & explicit deletion + persistence across adapter reconstruction
    upd = mem0.update_memory(tenant_id="tenant_a", scope="user", memory_id=mid1, user_id="u_a", content="User prefers light mode")
    assert upd is not None and upd["content"] == "User prefers light mode"

    reconstructed = Mem0Adapter(memory_store=AgentMemoryStore(model_repo=repo))
    assert reconstructed.get_memory(tenant_id="tenant_a", scope="user", memory_id=mid1, user_id="u_a")["content"] == "User prefers light mode"

    assert reconstructed.delete_memory(tenant_id="tenant_b", scope="user", memory_id=mid1, user_id="u_a") is False
    assert reconstructed.delete_memory(tenant_id="tenant_a", scope="user", memory_id=mid1, user_id="u_a") is True
    assert reconstructed.get_memory(tenant_id="tenant_a", scope="user", memory_id=mid1, user_id="u_a") is None


@pytest.mark.asyncio
async def test_mem0_retrieval_in_model_manager_and_outage_resilience() -> None:
    repo = _RealRuntimeRepo()
    repo.put_agent("tenant_a", "ag_mem", model_id="openrouter/gpt-4o-mini")
    repo.put_agent("tenant_a", "scope_user")

    mem_store = AgentMemoryStore(model_repo=repo)
    mem0 = Mem0Adapter(memory_store=mem_store)
    mem0.add_memory(tenant_id="tenant_a", scope="user", user_id="u_1", content="User prefers TypeScript examples")

    adapter = _StubExternalLLMAdapter()
    mm = _build_real_model_manager(repo, adapter)
    engine = ConversationalExecutionEngine(
        model_repo=repo,
        model_manager=mm,
        memory_store=mem_store,
        mem0_adapter=mem0,
    )

    p = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="ag_mem",
        session_id="sess_m",
        user_message="Write TypeScript snippet",
        explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Show TypeScript example", "user_id": "u_1"}}],
    )
    res = await engine.execute_plan(tenant_id="tenant_a", plan_id=p["plan"]["plan_id"])
    assert res.status == PlanStatus.COMPLETED.value
    assert res.steps[0].result["memory_hits"] >= 1

    # Outage resilience: broken mem0_adapter must NOT block agent turn
    class _BrokenMem0:
        def search_memory(self, **kwargs: Any) -> Any:
            raise RuntimeError("Mem0 unavailable")

        def extract_memories_from_turn(self, **kwargs: Any) -> Any:
            raise RuntimeError("Mem0 unavailable")

    engine_outage = ConversationalExecutionEngine(
        model_repo=repo,
        model_manager=mm,
        memory_store=mem_store,
        mem0_adapter=_BrokenMem0(),
    )
    p2 = await engine_outage.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="ag_mem",
        session_id="sess_m2",
        user_message="Resilient turn",
        explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Still works"}}],
    )
    res2 = await engine_outage.execute_plan(tenant_id="tenant_a", plan_id=p2["plan"]["plan_id"])
    assert res2.status == PlanStatus.COMPLETED.value
    assert res2.steps[0].result["memory_hits"] == 0

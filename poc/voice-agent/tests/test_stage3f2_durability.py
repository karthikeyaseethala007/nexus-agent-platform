"""
Stage 3F.2 — Durable Multi-Agent State, Recovery, and Execution Safety Tests.

Tests cross-process/restart recovery, optimistic concurrency, fencing nonces,
stale execution recovery to UNKNOWN, no-redispatch across restarts, memory TTL/deletion,
computer execution boundary classification, and API authorization failures.
"""

from __future__ import annotations

import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import jwt
import pytest
from fastapi.testclient import TestClient

from src.core.agent_library import AgentLibraryCatalog, AgentLibraryImporter
from src.core.agent_workspace import AgentMemoryStore, AgentTaskScheduler, AgentWorkspace
from src.core.agui_adapter import ApprovalGatedComputerExecutor
from src.core.auth import PrincipalAuthenticator
from src.core.model_persistence import (
    AgentConflictError,
    AmbiguousToolExecutionError,
    ConcurrentToolExecutionError,
)
from src.core.multi_agent import DelegationError, DelegationStatus, MultiAgentOrchestrator, SpecialistOutput
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _DurableContractRepo:
    """
    In-memory simulation of PostgresModelRepository's durable contracts
    (optimistic locking, fencing nonces, UNKNOWN recovery, and agent memory).
    """

    def __init__(self) -> None:
        self.agents: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.executions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.usage_events: List[Dict[str, Any]] = []

    def health_check(self) -> bool:
        return True

    def create_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        aid = agent["agent_id"]
        if (tenant_id, aid) in self.agents:
            raise AgentConflictError(f"Agent '{aid}' already exists.")
        rec = {
            **agent,
            "tenant_id": tenant_id,
            "revoked": False,
            "version": 1,
            "enabled": bool(agent.get("enabled", True)),
        }
        self.agents[(tenant_id, aid)] = rec
        return dict(rec)

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        rec = self.agents.get((tenant_id, agent_id))
        return dict(rec) if rec else None

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [dict(v) for (t, _), v in self.agents.items() if t == tenant_id]

    def update_agent(
        self,
        tenant_id: str,
        agent_id: str,
        updates: Dict[str, Any],
        *,
        expected_version: Optional[int] = None,
        allow_disabled_update: bool = False,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        cur = self.agents[(tenant_id, agent_id)]
        if cur.get("revoked"):
            raise AgentConflictError("Agent is revoked.")
        if not cur.get("enabled") and not allow_disabled_update:
            raise AgentConflictError("Agent is disabled.")
        if expected_version is not None and int(cur["version"]) != int(expected_version):
            raise AgentConflictError("Optimistic concurrency conflict.")
        cur.update(updates)
        cur["version"] = int(cur["version"]) + 1
        return dict(cur)

    def set_agent_enabled(
        self,
        tenant_id: str,
        agent_id: str,
        *,
        enabled: bool,
        expected_version: Optional[int] = None,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        cur = self.agents[(tenant_id, agent_id)]
        if cur.get("revoked"):
            raise AgentConflictError("Agent is revoked.")
        if expected_version is not None and int(cur["version"]) != int(expected_version):
            raise AgentConflictError("Optimistic concurrency conflict.")
        cur["enabled"] = bool(enabled)
        cur["version"] = int(cur["version"]) + 1
        return dict(cur)

    def revoke_agent(self, tenant_id: str, agent_id: str, *, reason: str = "revoked", actor_id: str = "system") -> Dict[str, Any]:
        cur = self.agents[(tenant_id, agent_id)]
        cur["revoked"] = True
        cur["enabled"] = False
        cur["version"] = int(cur["version"]) + 1
        return dict(cur)

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [{"model_id": "openrouter/gpt-4o-mini", "enabled": True, "credential_mode": "CENTRAL"}]

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))

    def register_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        requires_human_approval: bool = False,
        agent_id: Optional[str] = None,
        **_kwargs: Any,
    ) -> bool:
        key = (tenant_id, tool_execution_id)
        existing = self.executions.get(key)
        if existing is not None:
            st = existing["status"]
            if st == "COMMITTED":
                return False
            if st == "EXECUTING":
                raise ConcurrentToolExecutionError("Already executing.")
            if st == "UNKNOWN":
                raise AmbiguousToolExecutionError("Ambiguous UNKNOWN execution.")
        self.executions[key] = {
            "tenant_id": tenant_id,
            "tool_execution_id": tool_execution_id,
            "tool_name": tool_name,
            "arguments": arguments,
            "status": "PENDING_APPROVAL" if requires_human_approval else "PENDING",
            "execution_nonce": None,
            "result": None,
            "error": None,
            "updated_at": time.time(),
            "agent_id": agent_id,
        }
        return True

    def start_tool_execution_fenced(self, tenant_id: str, tool_execution_id: str) -> str:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if rec["status"] != "PENDING":
            raise ConcurrentToolExecutionError(f"Expected PENDING, got {rec['status']}.")
        nonce = secrets.token_hex(8)
        rec["status"] = "EXECUTING"
        rec["execution_nonce"] = nonce
        rec["updated_at"] = time.time()
        return nonce

    def commit_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        result_payload: Dict[str, Any],
        expected_nonce: Optional[str] = None,
    ) -> None:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if rec["status"] != "EXECUTING":
            raise ConcurrentToolExecutionError(f"Cannot commit from status '{rec['status']}'.")
        if expected_nonce is not None and rec.get("execution_nonce") != expected_nonce:
            raise ConcurrentToolExecutionError("Fencing nonce mismatch.")
        rec["status"] = "COMMITTED"
        rec["result_payload"] = result_payload
        rec["updated_at"] = time.time()

    def fail_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        error_details: str = "",
        is_ambiguous: bool = False,
        expected_nonce: Optional[str] = None,
    ) -> None:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if expected_nonce is not None and rec.get("execution_nonce") != expected_nonce:
            raise ConcurrentToolExecutionError("Fencing nonce mismatch.")
        rec["status"] = "UNKNOWN" if is_ambiguous else "FAILED"
        rec["error_details"] = error_details
        rec["updated_at"] = time.time()

    def get_tool_execution_record(self, tenant_id: str, tool_execution_id: str) -> Optional[Dict[str, Any]]:
        rec = self.executions.get((tenant_id, tool_execution_id))
        return dict(rec) if rec else None

    def recover_stale_executions(self, *, stale_timeout_sec: float = 60.0, tenant_id: Optional[str] = None) -> List[str]:
        now = time.time()
        recovered: List[str] = []
        for (t, eid), rec in self.executions.items():
            if tenant_id and t != tenant_id:
                continue
            if rec["status"] == "EXECUTING" and (now - rec["updated_at"]) >= stale_timeout_sec:
                rec["status"] = "UNKNOWN"
                rec["error"] = "stale_worker_crash"
                recovered.append(eid)
        return recovered

    def upsert_agent_memory(self, *, tenant_id: str, agent_id: str, namespace: str, key: str, value: Any, expires_at: Optional[float] = None, source: str = "agent") -> Dict[str, Any]:
        rec = self.agents[(tenant_id, agent_id)]
        vc = dict(rec.get("voice_config") or {})
        mem = dict(vc.get("agent_memory") or {})
        ns = dict(mem.get(namespace) or {})
        entry = {"namespace": namespace, "key": key, "value": value, "updated_at": time.time(), "expires_at": expires_at, "source": source}
        ns[key] = entry
        mem[namespace] = ns
        vc["agent_memory"] = mem
        rec["voice_config"] = vc
        return entry

    def get_agent_memory(self, *, tenant_id: str, agent_id: str, namespace: str, key: str) -> Optional[Dict[str, Any]]:
        rec = self.agents.get((tenant_id, agent_id))
        if not rec:
            return None
        entry = ((rec.get("voice_config") or {}).get("agent_memory") or {}).get(namespace, {}).get(key)
        if entry and entry.get("expires_at") is not None and float(entry["expires_at"]) <= time.time():
            return None
        return dict(entry) if entry else None

    def list_agent_memory(self, *, tenant_id: str, agent_id: str, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        rec = self.agents.get((tenant_id, agent_id))
        if not rec:
            return []
        mem = (rec.get("voice_config") or {}).get("agent_memory") or {}
        now = time.time()
        out = []
        for ns_name, entries in mem.items():
            if namespace is not None and ns_name != namespace:
                continue
            for e in entries.values():
                if e.get("expires_at") is None or float(e["expires_at"]) > now:
                    out.append(dict(e))
        return out

    def delete_agent_memory(self, *, tenant_id: str, agent_id: str, namespace: str, key: str) -> bool:
        rec = self.agents.get((tenant_id, agent_id))
        if not rec:
            return False
        vc = dict(rec.get("voice_config") or {})
        mem = dict(vc.get("agent_memory") or {})
        ns = dict(mem.get(namespace) or {})
        if key not in ns:
            return False
        del ns[key]
        mem[namespace] = ns
        vc["agent_memory"] = mem
        rec["voice_config"] = vc
        return True


# ---------------------------------------------------------------------------
# 1. Specialist Catalog Durability & Optimistic Concurrency
# ---------------------------------------------------------------------------


def test_catalog_restart_recovery_optimistic_lock_and_revocation() -> None:
    repo = _DurableContractRepo()
    importer = AgentLibraryImporter(allowed_tools_allowlist={"read_docs"})
    cat1 = AgentLibraryCatalog(model_repo=repo)

    report = importer.import_batch(
        tenant_id="tenant-a",
        definitions=[
            {
                "id": "sql-helper",
                "name": "SQL Helper",
                "description": "Helps write SQL queries.",
                "system_prompt": "Write safe read-only SQL.",
                "tools": ["read_docs"],
                "source_ref": "catalog/sql.md",
            }
        ],
    )
    cat1.register_import(report)

    # Simulate process restart with fresh AgentLibraryCatalog instance
    cat2 = AgentLibraryCatalog(model_repo=repo)
    loaded = cat2.load_from_repo(tenant_id="tenant-a")
    assert loaded == 1
    recovered = cat2.get(tenant_id="tenant-a", agent_id="sql-helper")
    assert recovered is not None
    assert recovered.enabled is False
    assert recovered.source_ref == "catalog/sql.md"

    # Stale expected_version triggers optimistic concurrency conflict
    with pytest.raises(AgentConflictError):
        cat2.activate_agent(
            tenant_id="tenant-a",
            agent_id="sql-helper",
            model_id="openrouter/gpt-4o-mini",
            expected_version=99,
        )

    # Valid activation succeeds
    activated = cat2.activate_agent(
        tenant_id="tenant-a",
        agent_id="sql-helper",
        model_id="openrouter/gpt-4o-mini",
    )
    assert activated["enabled"] is True

    # Revoked agent cannot be activated
    repo.revoke_agent("tenant-a", "sql-helper")
    with pytest.raises(PermissionError, match="revoked"):
        cat2.activate_agent(
            tenant_id="tenant-a",
            agent_id="sql-helper",
            model_id="openrouter/gpt-4o-mini",
        )


# ---------------------------------------------------------------------------
# 2. Cross-Process Task Scheduler Recovery & Fencing
# ---------------------------------------------------------------------------


def test_scheduler_crash_recovery_fencing_and_unknown_no_redispatch() -> None:
    repo = _DurableContractRepo()
    sched1 = AgentTaskScheduler(model_repo=repo)
    sched2 = AgentTaskScheduler(model_repo=repo)

    t1 = sched1.submit_background_task(
        tenant_id="tenant-a",
        agent_id="worker-1",
        idempotency_key="job-crash-1",
    )
    # Simulate worker crash mid-execution (EXECUTING left in DB)
    nonce = repo.start_tool_execution_fenced("tenant-a", t1.task_id)
    repo.executions[("tenant-a", t1.task_id)]["updated_at"] = time.time() - 120.0

    # Concurrent second process cannot submit duplicate while EXECUTING
    with pytest.raises(ConcurrentToolExecutionError):
        sched2.submit_background_task(
            tenant_id="tenant-a",
            agent_id="worker-1",
            idempotency_key="job-crash-1",
        )

    # Maintenance recovery marks stale EXECUTING -> UNKNOWN
    recovered = repo.recover_stale_executions(stale_timeout_sec=60.0, tenant_id="tenant-a")
    assert t1.task_id in recovered

    # Late commit with old nonce fails
    with pytest.raises(ConcurrentToolExecutionError):
        repo.commit_tool_execution("tenant-a", t1.task_id, {"late": True}, expected_nonce=nonce)

    # Restarted scheduler sees UNKNOWN and refuses re-dispatch
    with pytest.raises(AmbiguousToolExecutionError):
        sched2.submit_background_task(
            tenant_id="tenant-a",
            agent_id="worker-1",
            idempotency_key="job-crash-1",
        )
    assert sched2.get_durable_task_record(tenant_id="tenant-a", idempotency_key="job-crash-1")["status"] == "UNKNOWN"


# ---------------------------------------------------------------------------
# 3. Agent Memory Persistence, TTL, Deletion & Restart Recovery
# ---------------------------------------------------------------------------


def test_memory_persistence_restart_recovery_ttl_and_delete() -> None:
    repo = _DurableContractRepo()
    repo.create_agent("tenant-a", {"agent_id": "a1", "name": "A1", "model_id": "m1"})

    mem1 = AgentMemoryStore(model_repo=repo)
    mem1.put(tenant_id="tenant-a", agent_id="a1", key="persist", value="hello")
    mem1.put(tenant_id="tenant-a", agent_id="a1", key="ephemeral", value="bye", ttl_seconds=0.02)
    time.sleep(0.03)

    # New instance after restart reads from repo
    mem2 = AgentMemoryStore(model_repo=repo)
    assert mem2.get(tenant_id="tenant-a", agent_id="a1", key="persist").value == "hello"
    assert mem2.get(tenant_id="tenant-a", agent_id="a1", key="ephemeral") is None
    assert len(mem2.list_entries(tenant_id="tenant-a", agent_id="a1")) == 1

    assert mem2.delete(tenant_id="tenant-a", agent_id="a1", key="persist") is True
    assert mem2.get(tenant_id="tenant-a", agent_id="a1", key="persist") is None


# ---------------------------------------------------------------------------
# 4. Delegation Durable Reconstruction & UNKNOWN No-Redispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delegation_restart_reconstruction_and_unknown_guard() -> None:
    repo = _DurableContractRepo()
    for aid in ("parent", "spec"):
        repo.create_agent(
            "tenant-a",
            {
                "agent_id": aid,
                "name": aid,
                "model_id": "openrouter/gpt-4o-mini",
                "credential_mode": "CENTRAL",
                "system_prompt": "ok",
                "enabled": True,
            },
        )

    calls = 0

    async def _exec(cfg, prompt, ctx):
        nonlocal calls
        calls += 1
        return SpecialistOutput(summary="computed", evidence=["ev1"], tokens_used=50, cost_usd=0.001)

    orch1 = MultiAgentOrchestrator(model_repo=repo, specialist_executor=_exec)
    res1 = await orch1.delegate_task(
        tenant_id="tenant-a",
        parent_agent_id="parent",
        specialist_agent_id="spec",
        task_prompt="run",
        idempotency_key="durable-del-1",
    )
    assert res1.status == DelegationStatus.COMPLETED
    assert calls == 1

    # Restarted orchestrator reconstructs COMMITTED result without re-executing
    orch2 = MultiAgentOrchestrator(model_repo=repo, specialist_executor=_exec)
    res2 = await orch2.delegate_task(
        tenant_id="tenant-a",
        parent_agent_id="parent",
        specialist_agent_id="spec",
        task_prompt="run",
        idempotency_key="durable-del-1",
    )
    assert res2.status == DelegationStatus.COMPLETED
    assert res2.specialist_output.summary == "computed"
    assert calls == 1  # No duplicate execution

    # Mark another delegation UNKNOWN in durable ledger -> blocked on restart
    repo.register_tool_execution("tenant-a", "del:durable-unk-1", "agent.delegate", {})
    nonce = repo.start_tool_execution_fenced("tenant-a", "del:durable-unk-1")
    repo.fail_tool_execution("tenant-a", "del:durable-unk-1", "crash", is_ambiguous=True, expected_nonce=nonce)
    with pytest.raises(DelegationError, match="UNKNOWN"):
        await orch2.delegate_task(
            tenant_id="tenant-a",
            parent_agent_id="parent",
            specialist_agent_id="spec",
            task_prompt="run",
            idempotency_key="durable-unk-1",
        )


# ---------------------------------------------------------------------------
# 5. Computer Execution Boundary Classification & API Auth Rejections
# ---------------------------------------------------------------------------


def test_computer_executor_classification_and_api_auth_rejections(tmp_path: Path) -> None:
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="a1")
    exec_ctrl = ApprovalGatedComputerExecutor(workspace=ws)
    info = exec_ctrl.isolation_boundary_info()
    assert info["classification"] == "APPLICATION_LEVEL_GUARDED_EXECUTOR"
    assert info["os_kernel_sandbox"] is False

    secret = "stage3f2-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    repo = _DurableContractRepo()
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=repo),
        strict_startup=False,
    )
    client = TestClient(app)

    # Unauthenticated -> 401
    assert client.get("/api/v1/agents/library").status_code == 401

    # Missing agent:write permission -> 403
    now = int(time.time())
    read_only_tok = jwt.encode(
        {
            "sub": "u1",
            "tenant_id": "tenant-a",
            "permissions": ["agent:read"],
            "iat": now,
            "exp": now + 300,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        secret,
        algorithm="HS256",
    )
    resp = client.post(
        "/api/v1/agents/library/import",
        headers={"Authorization": f"Bearer {read_only_tok}"},
        json={"definitions": [{"id": "x", "description": "y"}]},
    )
    assert resp.status_code == 403

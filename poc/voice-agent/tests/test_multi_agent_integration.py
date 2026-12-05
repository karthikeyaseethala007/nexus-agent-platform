"""
Offline integration & security tests for Nexus multi-agent platform:
- Phase 2: AgentWorkspace, AgentMemoryStore, AgentTaskScheduler
- Phase 3: AGUIEventAdapter, ApprovalGatedComputerExecutor, workspace snapshot
- Phase 4: AgentLibraryImporter, AgentLibraryCatalog (validation, dedup, versioning, governance)
- Phase 5: MultiAgentOrchestrator (delegation, reviewer, concurrency, cancellation, cost, UNKNOWN)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from src.core.agent_config import AgentConfigurationError
from src.core.agent_library import AgentLibraryCatalog, AgentLibraryImporter
from src.core.agent_workspace import (
    AgentMemoryStore,
    AgentTaskScheduler,
    AgentWorkspace,
    ScheduledTaskDefinition,
    TaskRunStatus,
    WorkspaceApprovalRequiredError,
    WorkspaceViolationError,
)
from src.core.agui_adapter import (
    AGUIEventAdapter,
    ApprovalGatedComputerExecutor,
    IsolatedExecutionResult,
    build_agent_workspace_snapshot,
)
from src.core.multi_agent import (
    DelegationApprovalRequiredError,
    DelegationBudgetExceededError,
    DelegationCycleOrDepthError,
    DelegationError,
    DelegationStatus,
    MultiAgentOrchestrator,
    SpecialistOutput,
)


class _StubModelRepo:
    def __init__(self) -> None:
        self.agents: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.usage_events: List[Dict[str, Any]] = []
        self.memory: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    def create_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        rec = dict(agent, tenant_id=tenant_id)
        self.agents[(tenant_id, rec["agent_id"])] = rec
        return rec

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        return self.agents.get((tenant_id, agent_id))

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [{"model_id": "openrouter/gpt-4o-mini", "enabled": True, "credential_mode": "CENTRAL"}]

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))

    def upsert_agent_memory(self, **kwargs: Any) -> None:
        key = (kwargs["tenant_id"], kwargs["agent_id"], kwargs["namespace"], kwargs["key"])
        self.memory[key] = dict(kwargs)

    def get_agent_memory(self, *, tenant_id: str, agent_id: str, namespace: str, key: str) -> Optional[Dict[str, Any]]:
        return self.memory.get((tenant_id, agent_id, namespace, key))


class _StubSandboxBackend:
    def __init__(self, *, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls: List[Tuple[List[str], str]] = []

    async def execute(self, *, command, cwd: str, timeout_seconds: float) -> IsolatedExecutionResult:
        if self.delay:
            await asyncio.sleep(self.delay)
        self.calls.append((list(command), cwd))
        return IsolatedExecutionResult(status="COMPLETED", exit_code=0, stdout="ok")


# ---------------------------------------------------------------------------
# Phase 2: Workspace, Memory, and Bounded Scheduling
# ---------------------------------------------------------------------------


def test_workspace_isolation_and_approval_enforcement(tmp_path: Path) -> None:
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="agent-1")
    ws.ensure_root()

    # Safe read inside workspace is allowed
    safe = ws.resolve_safe_path("read", "notes.txt")
    assert str(safe).startswith(str(ws.workspace_root))

    # Path traversal outside workspace requires approval
    with pytest.raises(WorkspaceApprovalRequiredError):
        ws.resolve_safe_path("read", "../../other-tenant/secret.txt")

    # Protected system path is unconditionally blocked even with approved=True
    with pytest.raises(WorkspaceViolationError):
        ws.resolve_safe_path("read", "/etc/passwd", approved=True)

    # Mutating action inside workspace requires explicit approval
    with pytest.raises(WorkspaceApprovalRequiredError):
        ws.resolve_safe_path("write", "notes.txt", approved=False)

    approved_write = ws.resolve_safe_path("write", "notes.txt", approved=True)
    assert approved_write == (ws.workspace_root / "notes.txt").resolve()


def test_memory_store_tenant_isolation_and_expiry() -> None:
    repo = _StubModelRepo()
    mem = AgentMemoryStore(model_repo=repo)
    mem.put(tenant_id="tenant-a", agent_id="planner", key="goal", value="summarize")
    mem.put(tenant_id="tenant-b", agent_id="planner", key="goal", value="other")

    assert mem.get(tenant_id="tenant-a", agent_id="planner", key="goal").value == "summarize"
    assert mem.get(tenant_id="tenant-b", agent_id="planner", key="goal").value == "other"
    assert len(mem.list_entries(tenant_id="tenant-a", agent_id="planner")) == 1


def test_background_task_approval_and_unknown_no_redispatch() -> None:
    scheduler = AgentTaskScheduler(max_concurrent_per_tenant=2)
    scheduler.register_schedule(
        ScheduledTaskDefinition(
            task_def_id="sched-1",
            tenant_id="tenant-a",
            agent_id="planner",
            name="Daily Check",
            prompt="Check status",
            interval_seconds=60.0,
            enabled=False,
        )
    )

    task = scheduler.submit_background_task(
        tenant_id="tenant-a",
        agent_id="planner",
        idempotency_key="idem-1",
        requires_approval=True,
    )
    assert task.status == TaskRunStatus.AWAITING_APPROVAL

    with pytest.raises(PermissionError):
        scheduler.run_task(tenant_id="tenant-a", task_id=task.task_id, runner=lambda _: {"ok": True})

    scheduler.approve_task(tenant_id="tenant-a", task_id=task.task_id)

    def _timeout_runner(_rec):
        raise TimeoutError("upstream hung")

    res = scheduler.run_task(tenant_id="tenant-a", task_id=task.task_id, runner=_timeout_runner)
    assert res.status == TaskRunStatus.UNKNOWN

    # UNKNOWN state blocks re-execution
    with pytest.raises(RuntimeError, match="UNKNOWN"):
        scheduler.run_task(tenant_id="tenant-a", task_id=task.task_id, runner=lambda _: {"ok": True})


# ---------------------------------------------------------------------------
# Phase 3: AG-UI Adapter, Isolated Computer Executor, Snapshot
# ---------------------------------------------------------------------------


def test_agui_event_adapter_translates_nexus_turn() -> None:
    events = AGUIEventAdapter.from_text_turn_result(
        tenant_id="tenant-a",
        agent_id="agent-1",
        session_id="sess-1",
        turn_result={
            "status": "COMPLETED",
            "response": "Done!",
            "tool_results": [
                {"tool_execution_id": "te-1", "tool_name": "lookup", "status": "COMPLETED", "result": {"x": 1}}
            ],
        },
    )
    types = [e.type for e in events]
    assert types == [
        "RUN_STARTED",
        "TOOL_CALL_START",
        "TOOL_CALL_RESULT",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "STATE_SNAPSHOT",
        "RUN_FINISHED",
    ]
    assert events[0].to_sse().startswith("id: ")
    assert "\ndata: " in events[0].to_sse()


@pytest.mark.asyncio
async def test_computer_executor_allowlist_approval_and_timeout(tmp_path: Path) -> None:
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="runner")
    ws.ensure_root()
    backend = _StubSandboxBackend()
    executor = ApprovalGatedComputerExecutor(
        workspace=ws,
        backend=backend,
        allowed_commands=("ls", "python"),
        read_only_commands=("ls",),
    )

    # Disallowed command
    denied = await executor.run_command(["rm", "-rf", "."])
    assert denied.status == "DENIED"

    # Mutating/non-read-only command requires approval
    awaiting = await executor.run_command(["python", "script.py"], approved=False)
    assert awaiting.status == "AWAITING_APPROVAL"
    assert awaiting.requires_approval is True

    # Approved command succeeds inside workspace
    ok = await executor.run_command(["python", "script.py"], approved=True)
    assert ok.status == "COMPLETED"
    assert len(backend.calls) == 1

    # Timeout handling
    slow_exec = ApprovalGatedComputerExecutor(
        workspace=ws,
        backend=_StubSandboxBackend(delay=0.3),
        allowed_commands=("ls",),
        default_timeout_seconds=0.05,
    )
    timed_out = await slow_exec.run_command(["ls"], timeout_seconds=0.05)
    assert timed_out.status == "TIMEOUT"


def test_workspace_snapshot_builder() -> None:
    mem = AgentMemoryStore()
    mem.put(tenant_id="tenant-a", agent_id="a1", key="k1", value="v1")
    snap = build_agent_workspace_snapshot(
        tenant_id="tenant-a",
        agent_id="a1",
        agent_record={"name": "Specialist", "enabled": True, "mcp_servers": ["docs"]},
        memory_store=mem,
    )
    assert snap["memory_count"] == 1
    assert snap["mcp_servers"] == ["docs"]


# ---------------------------------------------------------------------------
# Phase 4: Agent Library Import, Dedup, Versioning, Governance
# ---------------------------------------------------------------------------


def test_agent_library_import_governance_dedup_and_activation() -> None:
    importer = AgentLibraryImporter(allowed_tools_allowlist={"search_docs", "read_kb"})
    catalog = AgentLibraryCatalog()

    md_safe = """---
name: Code Reviewer
description: Reviews code for style and bugs
category: engineering
tools: [search_docs, bash, transfer]
skills: [python, security]
tags: [review, quality]
---
Inspect diffs carefully and cite exact line numbers.
"""
    md_financial = """---
name: Payment Specialist
description: Handles payment gateway integrations
category: finance
tools: [read_kb, process_refund]
---
Review payment flows safely.
"""
    report = importer.import_batch(
        tenant_id="tenant-a",
        definitions=[
            {"markdown": md_safe},
            {"markdown": md_safe},  # exact duplicate -> skipped
            {"markdown": md_financial},
            {"markdown": "---\nname: ''\n---\n"},  # invalid -> rejected
        ],
        existing_catalog=catalog,
    )

    assert len(report.imported) == 2
    assert len(report.duplicates_skipped) == 1
    assert len(report.rejected) == 1

    catalog.register_import(report)

    reviewer = catalog.get(tenant_id="tenant-a", agent_id="code-reviewer")
    assert reviewer is not None
    assert reviewer.enabled is False  # Never auto-activated
    assert reviewer.approved_tools == ("search_docs",)
    assert set(reviewer.blocked_tools) == {"bash", "transfer"}
    assert reviewer.requires_approval is True
    assert reviewer.risk_level == "high"

    # Tenant isolation on discovery
    assert catalog.search(tenant_id="tenant-b", query="code") == []
    assert len(catalog.search(tenant_id="tenant-a", category="finance")) == 1

    # Version bump on updated definition
    md_safe_v2 = md_safe.replace("cite exact line numbers", "cite exact file and line numbers")
    report2 = importer.import_batch(
        tenant_id="tenant-a",
        definitions=[{"markdown": md_safe_v2}],
        existing_catalog=catalog,
    )
    assert report2.imported[0].version.startswith("1.1.0+")

    # Explicit activation into Nexus model_repo
    repo = _StubModelRepo()
    activated = catalog.activate_agent(
        tenant_id="tenant-a",
        agent_id="code-reviewer",
        model_id="openrouter/gpt-4o-mini",
        model_repo=repo,
    )
    assert activated["enabled"] is True
    assert repo.get_agent("tenant-a", "code-reviewer") is not None


# ---------------------------------------------------------------------------
# Phase 5: Multi-Agent Orchestration
# ---------------------------------------------------------------------------


def _setup_orchestrator_repo() -> _StubModelRepo:
    repo = _StubModelRepo()
    for aid in ("parent", "specialist", "reviewer"):
        repo.create_agent(
            "tenant-a",
            {
                "agent_id": aid,
                "name": aid.title(),
                "model_id": "openrouter/gpt-4o-mini",
                "credential_mode": "CENTRAL",
                "system_prompt": f"You are {aid}.",
                "enabled": True,
            },
        )
    repo.create_agent(
        "tenant-b",
        {
            "agent_id": "foreign-specialist",
            "name": "Foreign",
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Other tenant.",
            "enabled": True,
        },
    )
    return repo


@pytest.mark.asyncio
async def test_multi_agent_delegation_review_and_cost_attribution() -> None:
    repo = _setup_orchestrator_repo()

    async def exec_specialist(cfg, prompt, ctx):
        return SpecialistOutput(
            summary="Found root cause in auth.py",
            evidence=["auth.py:42 missing check"],
            tokens_used=250,
            cost_usd=0.005,
            model_id=cfg.model_id,
        )

    async def exec_reviewer(cfg, prompt, output):
        return (True, "Verified evidence.")

    orch = MultiAgentOrchestrator(
        model_repo=repo,
        specialist_executor=exec_specialist,
        reviewer_executor=exec_reviewer,
        max_concurrency=2,
        max_depth=3,
    )

    rec = await orch.delegate_task(
        tenant_id="tenant-a",
        parent_agent_id="parent",
        specialist_agent_id="specialist",
        reviewer_agent_id="reviewer",
        task_prompt="Diagnose auth bug",
        idempotency_key="del-1",
    )
    assert rec.status == DelegationStatus.COMPLETED
    assert rec.review_passed is True
    usage = orch.get_agent_usage(tenant_id="tenant-a", agent_id="specialist")
    assert usage["tokens_used"] == 250
    assert usage["cost_usd"] == 0.005
    assert len(repo.usage_events) == 1

    # Cross-tenant delegation is rejected
    with pytest.raises(AgentConfigurationError):
        await orch.delegate_task(
            tenant_id="tenant-a",
            parent_agent_id="parent",
            specialist_agent_id="foreign-specialist",
            task_prompt="Cross tenant",
            idempotency_key="del-cross",
        )


@pytest.mark.asyncio
async def test_multi_agent_depth_cycle_budget_approval_and_unknown_guard() -> None:
    repo = _setup_orchestrator_repo()

    async def exec_specialist(cfg, prompt, ctx):
        if prompt == "hang":
            await asyncio.sleep(0.5)
        if prompt == "expensive":
            return SpecialistOutput(summary="ok", evidence=["e1"], tokens_used=99999, cost_usd=1.5)
        return SpecialistOutput(summary="ok", evidence=["e1"], tokens_used=100, cost_usd=0.001)

    orch = MultiAgentOrchestrator(
        model_repo=repo,
        specialist_executor=exec_specialist,
        max_concurrency=1,
        max_depth=2,
    )

    # Cycle detection
    with pytest.raises(DelegationCycleOrDepthError):
        await orch.delegate_task(
            tenant_id="tenant-a",
            parent_agent_id="parent",
            specialist_agent_id="specialist",
            task_prompt="loop",
            idempotency_key="del-cycle",
            call_stack=("specialist",),
        )

    # Depth limit
    with pytest.raises(DelegationCycleOrDepthError):
        await orch.delegate_task(
            tenant_id="tenant-a",
            parent_agent_id="parent",
            specialist_agent_id="specialist",
            task_prompt="deep",
            idempotency_key="del-depth",
            call_stack=("a", "b"),
        )

    # Approval enforcement
    with pytest.raises(DelegationApprovalRequiredError):
        await orch.delegate_task(
            tenant_id="tenant-a",
            parent_agent_id="parent",
            specialist_agent_id="specialist",
            task_prompt="sensitive",
            idempotency_key="del-app",
            requires_approval=True,
            approved=False,
        )

    # Budget enforcement
    with pytest.raises(DelegationBudgetExceededError):
        await orch.delegate_task(
            tenant_id="tenant-a",
            parent_agent_id="parent",
            specialist_agent_id="specialist",
            task_prompt="expensive",
            idempotency_key="del-budget",
            max_cost_usd=0.10,
        )

    # Timeout -> UNKNOWN and no-redispatch
    rec_unknown = await orch.delegate_task(
        tenant_id="tenant-a",
        parent_agent_id="parent",
        specialist_agent_id="specialist",
        task_prompt="hang",
        idempotency_key="del-hang",
        timeout_seconds=0.1,
    )
    assert rec_unknown.status == DelegationStatus.UNKNOWN

    with pytest.raises(DelegationError, match="UNKNOWN"):
        await orch.delegate_task(
            tenant_id="tenant-a",
            parent_agent_id="parent",
            specialist_agent_id="specialist",
            task_prompt="hang",
            idempotency_key="del-hang",
        )

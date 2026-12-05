"""Unified Conversational Agent Execution & Workflow Integration (Stage 3H.2).

Extends Nexus's agent-to-media workflow into a general-purpose, durable
conversational execution system that reuses existing Nexus subsystems:
- TenantScopedMCPRegistry / MCPToolBridge
- MultiAgentOrchestrator
- IsolatedMediaCoordinator / media_tools
- AgentMemoryStore
- N8NWorkflowPolicy / N8NBridge
- PostgresModelRepository (durable execution records, fencing, UNKNOWN state)
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import inspect
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Set

from src.core.agent_config import (
    AgentConfigurationError,
    AuthorizedAgentConfig,
    HIGH_RISK_LEVELS,
    N8NWorkflowPolicy,
    resolve_authorized_agent_config,
)


class StepType(str, Enum):
    AGENT_TURN = "agent_turn"
    MCP_TOOL = "mcp_tool"
    MEDIA_WORKFLOW = "media_workflow"
    DELEGATE_AGENT = "delegate_agent"
    N8N_WORKFLOW = "n8n_workflow"
    MEMORY_OP = "memory_op"


class PlanStatus(str, Enum):
    PLANNED = "PLANNED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class StepStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    SKIPPED = "SKIPPED"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ExecutionPlanStep:
    step_id: str
    step_type: str
    title: str
    params: Dict[str, Any] = field(default_factory=dict)
    depends_on: List[str] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    requires_approval: bool = False
    status: str = StepStatus.PENDING.value
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_id": self.step_id,
            "step_type": self.step_type,
            "title": self.title,
            "params": copy.deepcopy(self.params),
            "depends_on": list(self.depends_on),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "requires_approval": bool(self.requires_approval),
            "status": self.status,
            "result": copy.deepcopy(self.result) if self.result is not None else None,
            "error": self.error,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExecutionPlanStep":
        return cls(
            step_id=str(data["step_id"]),
            step_type=str(data["step_type"]),
            title=str(data.get("title", data["step_id"])),
            params=copy.deepcopy(data.get("params") or {}),
            depends_on=list(data.get("depends_on") or []),
            estimated_cost_usd=float(data.get("estimated_cost_usd", 0.0)),
            requires_approval=bool(data.get("requires_approval", False)),
            status=str(data.get("status", StepStatus.PENDING.value)),
            result=copy.deepcopy(data.get("result")),
            error=data.get("error"),
            started_at=data.get("started_at"),
            completed_at=data.get("completed_at"),
        )


@dataclass
class ExecutionPlan:
    plan_id: str
    tenant_id: str
    agent_id: str
    session_id: str
    user_message: str
    steps: List[ExecutionPlanStep] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    requires_approval: bool = False
    approved: bool = False
    approved_by: Optional[str] = None
    approval_reason: Optional[str] = None
    status: str = PlanStatus.PLANNED.value
    idempotency_key: Optional[str] = None
    attempt: int = 1
    actual_cost_usd: float = 0.0
    total_tokens: int = 0
    fencing_nonce: Optional[str] = None
    error: Optional[str] = None
    final_output: Optional[Dict[str, Any]] = None
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "tenant_id": self.tenant_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "user_message": self.user_message,
            "steps": [s.to_dict() for s in self.steps],
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "requires_approval": bool(self.requires_approval),
            "approved": bool(self.approved),
            "approved_by": self.approved_by,
            "approval_reason": self.approval_reason,
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "attempt": int(self.attempt),
            "actual_cost_usd": float(self.actual_cost_usd),
            "total_tokens": int(self.total_tokens),
            "fencing_nonce": self.fencing_nonce,
            "error": self.error,
            "final_output": copy.deepcopy(self.final_output) if self.final_output is not None else None,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExecutionPlan":
        return cls(
            plan_id=str(data["plan_id"]),
            tenant_id=str(data["tenant_id"]),
            agent_id=str(data["agent_id"]),
            session_id=str(data["session_id"]),
            user_message=str(data.get("user_message", "")),
            steps=[ExecutionPlanStep.from_dict(s) for s in (data.get("steps") or [])],
            estimated_cost_usd=float(data.get("estimated_cost_usd", 0.0)),
            requires_approval=bool(data.get("requires_approval", False)),
            approved=bool(data.get("approved", False)),
            approved_by=data.get("approved_by"),
            approval_reason=data.get("approval_reason"),
            status=str(data.get("status", PlanStatus.PLANNED.value)),
            idempotency_key=data.get("idempotency_key"),
            attempt=int(data.get("attempt", 1)),
            actual_cost_usd=float(data.get("actual_cost_usd", 0.0)),
            total_tokens=int(data.get("total_tokens", 0)),
            fencing_nonce=data.get("fencing_nonce"),
            error=data.get("error"),
            final_output=copy.deepcopy(data.get("final_output")),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            updated_at=str(data.get("updated_at") or _utc_now_iso()),
        )


_MEDIA_KEYWORDS = re.compile(
    r"\b(video|render|media|voiceover|audio|clip|subtitle|storyboard|ffmpeg|image[- ]to[- ]video|text[- ]to[- ]video)\b",
    re.IGNORECASE,
)
_DELEGATE_KEYWORDS = re.compile(
    r"\b(delegate|specialist|researcher|scriptwriter|sub[- ]?agent)\b",
    re.IGNORECASE,
)
_N8N_KEYWORDS = re.compile(
    r"\b(n8n|webhook|automation workflow|trigger workflow)\b",
    re.IGNORECASE,
)
_MCP_KEYWORDS = re.compile(
    r"\b(mcp|tool|search_assets|lookup|fetch)\b",
    re.IGNORECASE,
)
_MEMORY_KEYWORDS = re.compile(
    r"\b(remember|save to memory|store preference|recall)\b",
    re.IGNORECASE,
)

_STEP_REF_RE = re.compile(r"^\$step\.([a-zA-Z0-9_-]+)\.([a-zA-Z0-9_.-]+)$")


def _resolve_param_refs(value: Any, step_results: Dict[str, Dict[str, Any]]) -> Any:
    if isinstance(value, str):
        m = _STEP_REF_RE.match(value.strip())
        if m:
            ref_step_id, attr_path = m.group(1), m.group(2)
            cur: Any = step_results.get(ref_step_id)
            for part in attr_path.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    return value
            return cur
        return value
    if isinstance(value, dict):
        return {k: _resolve_param_refs(v, step_results) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_param_refs(v, step_results) for v in value]
    return value


def _topological_order(steps: Sequence[ExecutionPlanStep]) -> List[ExecutionPlanStep]:
    by_id = {s.step_id: s for s in steps}
    if len(by_id) != len(steps):
        raise ValueError("Duplicate step_id in execution plan")
    for s in steps:
        for dep in s.depends_on:
            if dep not in by_id:
                raise ValueError(f"Step '{s.step_id}' depends on unknown step '{dep}'")
    ordered: List[ExecutionPlanStep] = []
    visiting: Set[str] = set()
    visited: Set[str] = set()

    def _visit(sid: str) -> None:
        if sid in visited:
            return
        if sid in visiting:
            raise ValueError(f"Cyclic dependency detected involving step '{sid}'")
        visiting.add(sid)
        for dep in by_id[sid].depends_on:
            _visit(dep)
        visiting.remove(sid)
        visited.add(sid)
        ordered.append(by_id[sid])

    for s in steps:
        _visit(s.step_id)
    return ordered


class ConversationalExecutionEngine:
    """Plans, authorizes, persists, and executes multi-step agent tasks."""

    PLAN_RECORD_PREFIX = "plan:"
    MEMORY_NAMESPACE = "conversation_plans"
    IDEMPOTENCY_NAMESPACE = "conversation_plan_idempotency"

    def __init__(
        self,
        *,
        model_repo: Any = None,
        model_manager: Any = None,
        mcp_bridge: Any = None,
        media_coordinator: Any = None,
        multi_agent_orchestrator: Any = None,
        memory_store: Any = None,
        n8n_bridge: Any = None,
        mem0_adapter: Any = None,
        approval_cost_threshold_usd: float = 0.25,
        strict_mode: bool = False,
    ) -> None:
        self.model_repo = model_repo
        self.model_manager = model_manager
        self.mcp_bridge = mcp_bridge
        self.media_coordinator = media_coordinator
        self.multi_agent_orchestrator = multi_agent_orchestrator
        self.memory_store = memory_store
        self.n8n_bridge = n8n_bridge
        self.mem0_adapter = mem0_adapter
        self.approval_cost_threshold_usd = float(approval_cost_threshold_usd)
        self.strict_mode = bool(strict_mode)
        self._plans_cache: Dict[str, ExecutionPlan] = {}
        self._idempotency_index: Dict[str, str] = {}

    @staticmethod
    def _exec_id(plan_id: str, attempt: int = 1) -> str:
        base = f"{ConversationalExecutionEngine.PLAN_RECORD_PREFIX}{plan_id}"
        return base if int(attempt) <= 1 else f"{base}:attempt:{int(attempt)}"

    @staticmethod
    def _idem_cache_key(tenant_id: str, idempotency_key: str) -> str:
        return f"{tenant_id}::{idempotency_key}"

    def _needs_structured_plan(
        self,
        user_message: str,
        explicit_steps: Optional[List[Dict[str, Any]]],
    ) -> bool:
        if explicit_steps:
            return True
        msg = (user_message or "").strip()
        if not msg:
            return False
        return bool(
            _MEDIA_KEYWORDS.search(msg)
            or _DELEGATE_KEYWORDS.search(msg)
            or _N8N_KEYWORDS.search(msg)
            or _MCP_KEYWORDS.search(msg)
            or _MEMORY_KEYWORDS.search(msg)
        )

    def _build_steps_from_message(
        self,
        user_message: str,
        *,
        agent_id: str,
        session_id: str,
    ) -> List[ExecutionPlanStep]:
        steps: List[ExecutionPlanStep] = []
        last_step_id: Optional[str] = None

        if _MEMORY_KEYWORDS.search(user_message):
            sid = "step_memory"
            steps.append(
                ExecutionPlanStep(
                    step_id=sid,
                    step_type=StepType.MEMORY_OP.value,
                    title="Persist conversational context in agent memory",
                    params={
                        "op": "put",
                        "namespace": "session_notes",
                        "key": f"note_{session_id}",
                        "value": {"summary": user_message[:500]},
                    },
                    depends_on=[],
                    estimated_cost_usd=0.0,
                    requires_approval=False,
                )
            )
            last_step_id = sid

        if _DELEGATE_KEYWORDS.search(user_message):
            sid = "step_delegate"
            steps.append(
                ExecutionPlanStep(
                    step_id=sid,
                    step_type=StepType.DELEGATE_AGENT.value,
                    title="Delegate specialist preparation task",
                    params={
                        "specialist_role": "researcher",
                        "task_prompt": user_message,
                        "token_budget": 1500,
                        "cost_budget_usd": 0.05,
                    },
                    depends_on=[last_step_id] if last_step_id else [],
                    estimated_cost_usd=0.05,
                    requires_approval=False,
                )
            )
            last_step_id = sid

        if _MEDIA_KEYWORDS.search(user_message):
            sid = "step_media"
            steps.append(
                ExecutionPlanStep(
                    step_id=sid,
                    step_type=StepType.MEDIA_WORKFLOW.value,
                    title="Create and render media project",
                    params={
                        "title": f"Chat Media ({session_id[:12]})",
                        "description": user_message[:400],
                        "scenes": [
                            {
                                "scene_id": "scene_1",
                                "title": "Main Scene",
                                "prompt": user_message[:200],
                                "duration_seconds": 1.0,
                            }
                        ],
                        "execute_render": True,
                    },
                    depends_on=[last_step_id] if last_step_id else [],
                    estimated_cost_usd=0.10,
                    requires_approval=True,
                )
            )
            last_step_id = sid

        if _N8N_KEYWORDS.search(user_message):
            sid = "step_n8n"
            steps.append(
                ExecutionPlanStep(
                    step_id=sid,
                    step_type=StepType.N8N_WORKFLOW.value,
                    title="Trigger authorized n8n workflow",
                    params={
                        "workflow_id": "default_automation",
                        "risk_level": "medium",
                        "payload": {"session_id": session_id, "message": user_message[:300]},
                    },
                    depends_on=[last_step_id] if last_step_id else [],
                    estimated_cost_usd=0.01,
                    requires_approval=True,
                )
            )
            last_step_id = sid

        if not steps and _MCP_KEYWORDS.search(user_message):
            steps.append(
                ExecutionPlanStep(
                    step_id="step_mcp",
                    step_type=StepType.MCP_TOOL.value,
                    title="Run tenant-scoped MCP tool",
                    params={"tool_name": "media_search_assets", "arguments": {"query": ""}},
                    depends_on=[],
                    estimated_cost_usd=0.0,
                    requires_approval=False,
                )
            )

        return steps

    def _normalize_explicit_steps(self, explicit_steps: List[Dict[str, Any]]) -> List[ExecutionPlanStep]:
        steps: List[ExecutionPlanStep] = []
        valid_types = {t.value for t in StepType}
        for idx, raw in enumerate(explicit_steps):
            stype = str(raw.get("step_type") or raw.get("type") or "")
            if stype not in valid_types:
                raise ValueError(f"Unsupported step_type '{stype}'")
            sid = str(raw.get("step_id") or f"step_{idx + 1}")
            req_approval = bool(raw.get("requires_approval", False))
            if stype in (StepType.MEDIA_WORKFLOW.value, StepType.N8N_WORKFLOW.value) and "requires_approval" not in raw:
                req_approval = True
            steps.append(
                ExecutionPlanStep(
                    step_id=sid,
                    step_type=stype,
                    title=str(raw.get("title") or sid),
                    params=copy.deepcopy(raw.get("params") or {}),
                    depends_on=list(raw.get("depends_on") or []),
                    estimated_cost_usd=float(raw.get("estimated_cost_usd", 0.0)),
                    requires_approval=req_approval,
                )
            )
        return _topological_order(steps)

    async def _register_execution_record(
        self,
        plan: ExecutionPlan,
        *,
        exec_id: str,
        requires_human_approval: bool,
        request_token: Optional[str] = None,
    ) -> None:
        if self.model_repo is None:
            return
        fn = self.model_repo.register_tool_execution
        kwargs: Dict[str, Any] = {
            "tenant_id": plan.tenant_id,
            "tool_execution_id": exec_id,
            "tool_name": "conversational_execution_plan",
            "arguments": plan.to_dict(),
            "requires_human_approval": requires_human_approval,
            "agent_id": plan.agent_id,
        }
        sig = inspect.signature(fn)
        if "session_id" in sig.parameters:
            kwargs["session_id"] = plan.session_id
        if "request_token" in sig.parameters and request_token is not None:
            kwargs["request_token"] = request_token
        reg = fn(**kwargs)
        if inspect.isawaitable(reg):
            await reg

    async def _persist_new_plan(self, plan: ExecutionPlan, *, request_token: Optional[str] = None) -> None:
        self._plans_cache[plan.plan_id] = plan
        if plan.idempotency_key:
            self._idempotency_index[self._idem_cache_key(plan.tenant_id, plan.idempotency_key)] = plan.plan_id

        await self._register_execution_record(
            plan,
            exec_id=self._exec_id(plan.plan_id, plan.attempt),
            requires_human_approval=plan.requires_approval and not plan.approved,
            request_token=request_token,
        )

        if self.memory_store is not None:
            put_res = self.memory_store.put(
                tenant_id=plan.tenant_id,
                agent_id=plan.agent_id,
                namespace=self.MEMORY_NAMESPACE,
                key=plan.plan_id,
                value=plan.to_dict(),
            )
            if inspect.isawaitable(put_res):
                await put_res
            if plan.idempotency_key:
                idem_res = self.memory_store.put(
                    tenant_id=plan.tenant_id,
                    agent_id=plan.agent_id,
                    namespace=self.IDEMPOTENCY_NAMESPACE,
                    key=plan.idempotency_key,
                    value={"plan_id": plan.plan_id},
                )
                if inspect.isawaitable(idem_res):
                    await idem_res

    async def _persist_plan_snapshot(self, plan: ExecutionPlan) -> None:
        plan.updated_at = _utc_now_iso()
        self._plans_cache[plan.plan_id] = plan
        if self.memory_store is not None:
            put_res = self.memory_store.put(
                tenant_id=plan.tenant_id,
                agent_id=plan.agent_id,
                namespace=self.MEMORY_NAMESPACE,
                key=plan.plan_id,
                value=plan.to_dict(),
            )
            if inspect.isawaitable(put_res):
                await put_res

    async def _lookup_durable_idempotency(
        self,
        tenant_id: str,
        agent_id: str,
        idempotency_key: str,
    ) -> Optional[str]:
        if self.memory_store is not None:
            entry = self.memory_store.get(
                tenant_id=tenant_id,
                agent_id=agent_id,
                namespace=self.IDEMPOTENCY_NAMESPACE,
                key=idempotency_key,
            )
            if inspect.isawaitable(entry):
                entry = await entry
            val = entry.get("value") if isinstance(entry, dict) else getattr(entry, "value", None)
            if isinstance(val, dict) and val.get("plan_id"):
                return str(val["plan_id"])
        if self.model_repo is not None and hasattr(self.model_repo, "list_agent_memory"):
            entries = self.model_repo.list_agent_memory(
                tenant_id=tenant_id,
                agent_id=agent_id,
                namespace=self.IDEMPOTENCY_NAMESPACE,
            )
            if inspect.isawaitable(entries):
                entries = await entries
            for entry in entries or []:
                if isinstance(entry, dict) and entry.get("key") == idempotency_key:
                    val = entry.get("value")
                    if isinstance(val, dict) and val.get("plan_id"):
                        return str(val["plan_id"])
        return None

    async def analyze_and_plan(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        session_id: str,
        user_message: str,
        idempotency_key: Optional[str] = None,
        explicit_steps: Optional[List[Dict[str, Any]]] = None,
        cost_limit_usd: Optional[float] = None,
        auto_approve: bool = False,
        request_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        if idempotency_key:
            cached_id = self._idempotency_index.get(self._idem_cache_key(tenant_id, idempotency_key))
            if not cached_id:
                cached_id = await self._lookup_durable_idempotency(tenant_id, agent_id, idempotency_key)
            if cached_id:
                existing = await self.resume_or_get_plan(tenant_id, cached_id)
                if existing is not None:
                    return {
                        "needs_plan": True,
                        "idempotent_replay": True,
                        "plan": existing.to_dict(),
                    }

        if not self._needs_structured_plan(user_message, explicit_steps):
            return {
                "needs_plan": False,
                "reason": "lightweight_chat",
                "plan": None,
            }

        steps = (
            self._normalize_explicit_steps(explicit_steps)
            if explicit_steps is not None
            else self._build_steps_from_message(user_message, agent_id=agent_id, session_id=session_id)
        )
        steps = _topological_order(steps)
        est_cost = round(sum(float(s.estimated_cost_usd) for s in steps), 6)

        if cost_limit_usd is not None and est_cost > float(cost_limit_usd):
            raise ValueError(
                f"Estimated plan cost ${est_cost:.4f} exceeds configured limit ${float(cost_limit_usd):.4f}"
            )

        requires_approval = any(s.requires_approval for s in steps) or est_cost > self.approval_cost_threshold_usd
        approved = bool(auto_approve) if requires_approval else True
        status = (
            PlanStatus.AWAITING_APPROVAL.value
            if (requires_approval and not approved)
            else PlanStatus.APPROVED.value if requires_approval else PlanStatus.PLANNED.value
        )

        plan = ExecutionPlan(
            plan_id=f"plan_{uuid.uuid4().hex[:16]}",
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id=session_id,
            user_message=user_message,
            steps=steps,
            estimated_cost_usd=est_cost,
            requires_approval=requires_approval,
            approved=approved,
            approved_by="auto" if (requires_approval and approved) else None,
            status=status,
            idempotency_key=idempotency_key,
        )
        await self._persist_new_plan(plan, request_token=request_token)
        return {
            "needs_plan": True,
            "idempotent_replay": False,
            "plan": plan.to_dict(),
        }

    async def resume_or_get_plan(self, tenant_id: str, plan_id: str) -> Optional[ExecutionPlan]:
        cached = self._plans_cache.get(plan_id)
        if cached is not None:
            if cached.tenant_id != tenant_id:
                raise PermissionError(f"Tenant '{tenant_id}' cannot access plan '{plan_id}'")
            return cached

        if self.model_repo is None:
            return None

        payload: Optional[Dict[str, Any]] = None
        rec = self.model_repo.get_tool_execution_record(tenant_id, self._exec_id(plan_id))
        if inspect.isawaitable(rec):
            rec = await rec
        if payload is None and rec is not None and rec.get("agent_id"):
            ag_id = str(rec["agent_id"])
            if hasattr(self.model_repo, "get_agent_memory"):
                mem_entry = self.model_repo.get_agent_memory(
                    tenant_id=tenant_id,
                    agent_id=ag_id,
                    namespace=self.MEMORY_NAMESPACE,
                    key=plan_id,
                )
                if inspect.isawaitable(mem_entry):
                    mem_entry = await mem_entry
                if isinstance(mem_entry, dict):
                    val = mem_entry.get("value")
                    if isinstance(val, dict) and "plan_id" in val:
                        payload = val
            if payload is None and hasattr(self.model_repo, "list_agent_memory"):
                entries = self.model_repo.list_agent_memory(
                    tenant_id=tenant_id,
                    agent_id=ag_id,
                    namespace=self.MEMORY_NAMESPACE,
                )
                if inspect.isawaitable(entries):
                    entries = await entries
                for entry in entries or []:
                    if isinstance(entry, dict) and entry.get("key") == plan_id:
                        val = entry.get("value")
                        if isinstance(val, dict) and "plan_id" in val:
                            payload = val
                            break

        if payload is None and rec:
            candidate = rec.get("result_payload") or rec.get("arguments")
            if isinstance(candidate, dict) and "plan_id" in candidate:
                payload = candidate

        if payload is None:
            return None

        plan = ExecutionPlan.from_dict(payload)
        if plan.tenant_id != tenant_id:
            raise PermissionError(f"Tenant '{tenant_id}' cannot access plan '{plan_id}'")

        if plan.attempt > 1:
            latest_rec = self.model_repo.get_tool_execution_record(
                tenant_id, self._exec_id(plan.plan_id, plan.attempt)
            )
            if inspect.isawaitable(latest_rec):
                latest_rec = await latest_rec
            if latest_rec:
                rec = latest_rec

        if rec:
            repo_status = str(rec.get("status") or "").upper()
            if repo_status == "UNKNOWN":
                plan.status = PlanStatus.UNKNOWN.value
            elif repo_status in ("REJECTED", "CANCELLED"):
                plan.status = PlanStatus.CANCELLED.value
                plan.approved = False
                if rec.get("rejection_reason"):
                    plan.approval_reason = rec.get("rejection_reason")
            elif repo_status in ("COMMITTED", "COMPLETED") and plan.status not in (
                PlanStatus.COMPLETED.value,
                PlanStatus.CANCELLED.value,
            ):
                plan.status = PlanStatus.COMPLETED.value
            elif repo_status == "PENDING" and plan.requires_approval and plan.status == PlanStatus.AWAITING_APPROVAL.value:
                plan.approved = True
                plan.approved_by = rec.get("approved_by") or plan.approved_by
                plan.status = PlanStatus.APPROVED.value

        self._plans_cache[plan.plan_id] = plan
        if plan.idempotency_key:
            self._idempotency_index[self._idem_cache_key(plan.tenant_id, plan.idempotency_key)] = plan.plan_id
        return plan

    async def list_session_plans(
        self,
        tenant_id: str,
        session_id: str,
        *,
        agent_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        plan_ids: List[str] = []
        entries = None
        if self.memory_store is not None and agent_id is not None:
            entries = self.memory_store.list_entries(
                tenant_id=tenant_id,
                agent_id=agent_id,
                namespace=self.MEMORY_NAMESPACE,
            )
        elif self.model_repo is not None and hasattr(self.model_repo, "list_agent_memory"):
            if agent_id is not None:
                entries = self.model_repo.list_agent_memory(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    namespace=self.MEMORY_NAMESPACE,
                )
            elif hasattr(self.model_repo, "list_agents"):
                all_entries: List[Dict[str, Any]] = []
                agents = self.model_repo.list_agents(tenant_id)
                if inspect.isawaitable(agents):
                    agents = await agents
                for ag in agents or []:
                    ag_id = ag.get("agent_id") if isinstance(ag, dict) else None
                    if ag_id:
                        sub = self.model_repo.list_agent_memory(
                            tenant_id=tenant_id,
                            agent_id=ag_id,
                            namespace=self.MEMORY_NAMESPACE,
                        )
                        if inspect.isawaitable(sub):
                            sub = await sub
                        all_entries.extend(sub or [])
                entries = all_entries
        if inspect.isawaitable(entries):
            entries = await entries
        for entry in entries or []:
            val = entry.get("value") if isinstance(entry, dict) else getattr(entry, "value", None)
            if isinstance(val, dict) and val.get("session_id") == session_id and val.get("plan_id"):
                plan_ids.append(str(val["plan_id"]))

        for pid, cached in self._plans_cache.items():
            if cached.tenant_id == tenant_id and cached.session_id == session_id and pid not in plan_ids:
                plan_ids.append(pid)

        results: List[Dict[str, Any]] = []
        for pid in plan_ids:
            plan = await self.resume_or_get_plan(tenant_id, pid)
            if plan is not None:
                results.append(plan.to_dict())
        results.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return results

    async def approve_plan(
        self,
        *,
        tenant_id: str,
        plan_id: str,
        approved_by: str,
        decision: str = "approve",
        reason: str = "",
        approval_token: Optional[str] = None,
    ) -> ExecutionPlan:
        plan = await self.resume_or_get_plan(tenant_id, plan_id)
        if plan is None:
            raise KeyError(f"Plan '{plan_id}' not found")
        if plan.status in (PlanStatus.COMPLETED.value, PlanStatus.UNKNOWN.value, PlanStatus.CANCELLED.value):
            raise ValueError(f"Cannot modify approval for plan in status '{plan.status}'")

        normalized = (decision or "approve").strip().lower()
        is_reject = normalized in ("reject", "rejected", "deny", "cancel")

        exec_id = self._exec_id(plan.plan_id, plan.attempt)
        if self.model_repo is not None and approval_token is not None:
            if is_reject and hasattr(self.model_repo, "reject_tool_execution"):
                rej = self.model_repo.reject_tool_execution(
                    tenant_id,
                    exec_id,
                    approval_token,
                    reason=reason or "Rejected by reviewer",
                )
                if inspect.isawaitable(rej):
                    await rej
            elif not is_reject and hasattr(self.model_repo, "approve_tool_execution"):
                app_res = self.model_repo.approve_tool_execution(
                    tenant_id,
                    exec_id,
                    approval_token,
                )
                if inspect.isawaitable(app_res):
                    await app_res

        if is_reject:
            plan.approved = False
            plan.approved_by = approved_by
            plan.approval_reason = reason or "Rejected by reviewer"
            plan.status = PlanStatus.CANCELLED.value
        else:
            plan.approved = True
            plan.approved_by = approved_by
            plan.approval_reason = reason or "Approved"
            plan.status = PlanStatus.APPROVED.value

        await self._persist_plan_snapshot(plan)
        if self.model_repo is not None and approval_token is None:
            if plan.status == PlanStatus.CANCELLED.value:
                nonce = self.model_repo.start_tool_execution_fenced(tenant_id, exec_id)
                if inspect.isawaitable(nonce):
                    nonce = await nonce
                plan.fencing_nonce = nonce
                fail_res = self.model_repo.fail_tool_execution(
                    tenant_id,
                    exec_id,
                    error_details=plan.approval_reason or "Rejected",
                    is_ambiguous=False,
                    expected_nonce=nonce,
                )
                if inspect.isawaitable(fail_res):
                    await fail_res
        return plan

    async def _invoke_model_manager(
        self,
        *,
        cfg: AuthorizedAgentConfig,
        prompt: str,
        session_id: str,
        request_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.7,
        fallback_models: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if self.model_manager is None:
            raise RuntimeError("ModelManager is not configured")
        from src.core.model_manager import ChatRequest, ModelManagerError, ProviderTimeoutError

        req = ChatRequest(
            messages=[
                {"role": "system", "content": cfg.system_prompt},
                {"role": "user", "content": prompt},
            ],
            model_id=cfg.model_id,
            tenant_id=cfg.tenant_id,
            agent_id=cfg.agent_id,
            credential_mode=cfg.credential_mode,
            request_id=request_id,
            temperature=temperature,
            max_tokens=max_tokens,
            session_id=session_id,
        )
        fallbacks = list(fallback_models or getattr(cfg, "fallback_models", ()) or ())
        if not fallbacks and self.model_repo is not None and hasattr(self.model_repo, "get_agent"):
            ag_rec = self.model_repo.get_agent(cfg.tenant_id, cfg.agent_id)
            if isinstance(ag_rec, dict):
                fallbacks = list(ag_rec.get("fallback_models") or (ag_rec.get("voice_config") or {}).get("fallback_models") or ())
        try:
            if hasattr(self.model_manager, "execute_chat_with_fallback"):
                resp = await self.model_manager.execute_chat_with_fallback(req, fallback_candidates=fallbacks or None)
            elif hasattr(self.model_manager, "chat_completion"):
                resp = await self.model_manager.chat_completion(
                    tenant_id=cfg.tenant_id,
                    model_id=cfg.model_id,
                    messages=req.messages,
                )
            else:
                raise RuntimeError("ModelManager does not support execute_chat_with_fallback")
        except (asyncio.TimeoutError, TimeoutError, ProviderTimeoutError) as exc:
            raise _AmbiguousStepError(f"ModelManager execution timed out: {exc}") from exc
        except ModelManagerError as exc:
            cause = getattr(exc, "__cause__", None)
            if isinstance(cause, (asyncio.TimeoutError, TimeoutError, ProviderTimeoutError)) or "timeout" in str(exc).lower():
                raise _AmbiguousStepError(f"ModelManager execution timed out: {exc}") from exc
            raise

        usage_obj = getattr(resp, "usage", None)
        input_tokens = int(getattr(usage_obj, "prompt_tokens", None) or getattr(usage_obj, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage_obj, "completion_tokens", None) or getattr(usage_obj, "output_tokens", 0) or 0)
        total_tokens = int(getattr(usage_obj, "total_tokens", None) or getattr(resp, "total_tokens", 0) or (input_tokens + output_tokens))
        cost_usd = float(getattr(resp, "cost_usd", 0.0) or 0.0)
        content = str(getattr(resp, "content", None) or getattr(resp, "text", None) or "")
        return {
            "content": content,
            "model_id": str(getattr(resp, "model_id", cfg.model_id)),
            "provider": str(getattr(resp, "provider", "")),
            "cost_usd": cost_usd,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
            },
            "request_id": getattr(resp, "request_id", request_id),
        }

    def _get_or_create_orchestrator(self) -> Any:
        if self.multi_agent_orchestrator is not None:
            return self.multi_agent_orchestrator
        if self.model_manager is None or self.model_repo is None:
            raise RuntimeError("MultiAgentOrchestrator is not configured")
        from src.core.multi_agent import MultiAgentOrchestrator, SpecialistOutput

        async def _real_specialist_executor(cfg: AuthorizedAgentConfig, prompt: str, _ctx: Any) -> SpecialistOutput:
            out = await self._invoke_model_manager(
                cfg=cfg,
                prompt=prompt,
                session_id=str((_ctx or {}).get("session_id") or ""),
                request_id=str((_ctx or {}).get("delegation_id") or f"del-{uuid.uuid4().hex[:12]}"),
            )
            return SpecialistOutput(
                summary=out["content"],
                evidence=[f"model:{out['model_id']}"],
                tokens_used=int(out["usage"]["total_tokens"]),
                cost_usd=float(out["cost_usd"]),
                model_id=out["model_id"],
            )

        self.multi_agent_orchestrator = MultiAgentOrchestrator(
            model_repo=self.model_repo,
            model_manager=self.model_manager,
            specialist_executor=_real_specialist_executor,
            strict_mode=self.strict_mode,
        )
        return self.multi_agent_orchestrator

    async def _run_step(
        self,
        plan: ExecutionPlan,
        step: ExecutionPlanStep,
        resolved_params: Dict[str, Any],
        authorized_config: Optional[AuthorizedAgentConfig],
    ) -> Dict[str, Any]:
        stype = step.step_type

        if stype == StepType.AGENT_TURN.value:
            if authorized_config is None:
                raise PermissionError(f"Agent '{plan.agent_id}' is not authorized")
            prompt = str(resolved_params.get("prompt") or resolved_params.get("message") or plan.user_message)
            user_id = resolved_params.get("user_id")
            memory_hits = 0
            if self.mem0_adapter is not None:
                try:
                    mems = self.mem0_adapter.search_memory(
                        tenant_id=plan.tenant_id,
                        query=prompt,
                        user_id=user_id,
                        agent_id=plan.agent_id,
                        session_id=plan.session_id,
                    )
                    memory_hits = len(mems)
                    ctx_block = self.mem0_adapter.format_untrusted_context(mems)
                    if ctx_block:
                        prompt = f"{ctx_block}\n\nUser request: {prompt}"
                except Exception:
                    memory_hits = 0

            out = await self._invoke_model_manager(
                cfg=authorized_config,
                prompt=prompt,
                session_id=plan.session_id,
                request_id=f"{plan.plan_id}:{step.step_id}:att{plan.attempt}",
                max_tokens=int(resolved_params.get("max_tokens", 1024)),
                temperature=float(resolved_params.get("temperature", 0.7)),
            )
            out["memory_hits"] = memory_hits
            if self.mem0_adapter is not None:
                try:
                    self.mem0_adapter.extract_memories_from_turn(
                        tenant_id=plan.tenant_id,
                        user_id=user_id,
                        agent_id=plan.agent_id,
                        session_id=plan.session_id,
                        user_message=str(resolved_params.get("prompt") or resolved_params.get("message") or plan.user_message),
                    )
                except Exception:
                    pass
            plan.actual_cost_usd = round(plan.actual_cost_usd + float(out.get("cost_usd", 0.0)), 6)
            plan.total_tokens += int(out.get("usage", {}).get("total_tokens", 0))
            return out

        if stype == StepType.MCP_TOOL.value:
            if self.mcp_bridge is None:
                raise RuntimeError("MCPToolBridge is not configured")
            tool_name = str(resolved_params.get("tool_name") or "")
            if not tool_name:
                raise ValueError("mcp_tool step requires 'tool_name'")
            arguments = dict(resolved_params.get("arguments") or {})
            from src.tools.agent_reach_adapter import AGENT_REACH_TOOL_NAMES, _AGENT_REACH_CTX

            tok = None
            if tool_name in AGENT_REACH_TOOL_NAMES:
                tok = _AGENT_REACH_CTX.set(
                    {
                        "tenant_id": plan.tenant_id,
                        "agent_id": plan.agent_id,
                        "user_confirmed": bool(plan.approved),
                    }
                )
            try:
                res = await self.mcp_bridge.execute_tool(
                    tenant_id=plan.tenant_id,
                    tool_name=tool_name,
                    arguments=arguments,
                    agent_id=plan.agent_id,
                    user_confirmed=bool(plan.approved),
                )
            finally:
                if tok is not None:
                    _AGENT_REACH_CTX.reset(tok)
            if isinstance(res, dict) and (
                res.get("reconciliation_required") or res.get("status") == "unknown_reconciliation_required"
            ):
                raise _AmbiguousStepError(
                    res.get("message") or f"MCP tool '{tool_name}' returned UNKNOWN / reconciliation_required",
                    raw=res,
                )
            if isinstance(res, dict) and res.get("status") == "blocked":
                raise PermissionError(res.get("message") or res.get("error_code") or f"MCP tool '{tool_name}' blocked")
            if isinstance(res, dict) and res.get("status") == "error":
                raise RuntimeError(res.get("message") or res.get("error_code") or f"MCP tool '{tool_name}' failed")
            return res if isinstance(res, dict) else {"result": res}

        if stype == StepType.MEDIA_WORKFLOW.value:
            if self.media_coordinator is None:
                raise RuntimeError("IsolatedMediaCoordinator is not configured")
            if not plan.approved:
                raise PermissionError("Media workflow execution requires approval")

            scenes = list(resolved_params.get("scenes") or [])
            title = str(resolved_params.get("title") or f"Plan {plan.plan_id}")
            script_text = str(
                resolved_params.get("script_text")
                or "\n".join(str(s.get("prompt") or s.get("title") or "") for s in scenes if isinstance(s, dict)).strip()
                or resolved_params.get("description")
                or plan.user_message[:300]
            )
            scene_durations = [float(s.get("duration_seconds", 1.0)) for s in scenes if isinstance(s, dict)] or None

            proj = self.media_coordinator.create_project(
                tenant_id=plan.tenant_id,
                title=title,
                script_text=script_text,
                scene_durations=scene_durations,
            )
            proj_dict = (
                proj.to_dict()
                if hasattr(proj, "to_dict")
                else dataclasses.asdict(proj)
                if dataclasses.is_dataclass(proj)
                else dict(proj)
            )
            out: Dict[str, Any] = {"project": proj_dict}

            if resolved_params.get("execute_render") and scenes and proj_dict.get("scene_assets"):
                job = self.media_coordinator.submit_project_render(
                    tenant_id=plan.tenant_id,
                    project_id=proj_dict["project_id"],
                    agent_id=plan.agent_id,
                    approved=bool(plan.approved),
                )
                job_dict = (
                    job.to_dict()
                    if hasattr(job, "to_dict")
                    else dataclasses.asdict(job)
                    if dataclasses.is_dataclass(job)
                    else dict(job)
                )
                out["render_job"] = job_dict
            return out

        if stype == StepType.DELEGATE_AGENT.value:
            orch = self._get_or_create_orchestrator()
            del_fn = orch.delegate_task
            spec_id = str(
                resolved_params.get("specialist_agent_id")
                or resolved_params.get("specialist_role")
                or "researcher"
            )
            kwargs = {
                "tenant_id": plan.tenant_id,
                "parent_agent_id": plan.agent_id,
                "specialist_agent_id": spec_id,
                "specialist_role": str(resolved_params.get("specialist_role") or spec_id),
                "task_prompt": str(resolved_params.get("task_prompt") or plan.user_message),
                "idempotency_key": f"{plan.plan_id}:{step.step_id}:att{plan.attempt}",
                "max_tokens": int(resolved_params.get("token_budget", resolved_params.get("max_tokens", 1500))),
                "token_budget": int(resolved_params.get("token_budget", 1500)),
                "max_cost_usd": float(resolved_params.get("cost_budget_usd", step.estimated_cost_usd or 0.05)),
                "cost_budget_usd": float(resolved_params.get("cost_budget_usd", step.estimated_cost_usd or 0.05)),
                "parent_execution_id": plan.plan_id,
                "requires_approval": bool(step.requires_approval),
                "approved": bool(plan.approved),
            }
            sig = inspect.signature(del_fn)
            filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
            res = del_fn(**filtered)
            if inspect.isawaitable(res):
                res = await res
            if hasattr(res, "__dict__") and not isinstance(res, dict):
                status_val = str(getattr(getattr(res, "status", "COMPLETED"), "value", getattr(res, "status", "COMPLETED")))
                if status_val.upper() == "UNKNOWN":
                    raise _AmbiguousStepError(f"Delegation returned UNKNOWN: {getattr(res, 'error', '')}")
                raw_out = getattr(res, "specialist_output", None)
                if raw_out is None:
                    raw_out = getattr(res, "output", None)
                out_data = dataclasses.asdict(raw_out) if dataclasses.is_dataclass(raw_out) else raw_out
                if isinstance(out_data, dict):
                    plan.actual_cost_usd = round(plan.actual_cost_usd + float(out_data.get("cost_usd", 0.0) or 0.0), 6)
                    plan.total_tokens += int(out_data.get("tokens_used", 0) or 0)
                return {
                    "delegation_id": getattr(res, "delegation_id", None),
                    "status": status_val,
                    "output": out_data,
                }
            return res if isinstance(res, dict) else {"result": res}

        if stype == StepType.N8N_WORKFLOW.value:
            workflow_id = str(resolved_params.get("workflow_id") or "")
            risk_level = str(resolved_params.get("risk_level") or "medium").lower()
            if authorized_config is None:
                raise PermissionError("n8n workflow execution is disabled by agent policy")
            policies = getattr(authorized_config, "n8n_workflow_policies", {}) or {}
            allowed_wfs = tuple(getattr(authorized_config, "n8n_workflows", ()) or ())
            policy: Optional[N8NWorkflowPolicy] = policies.get(workflow_id)
            if workflow_id not in allowed_wfs and policy is None:
                raise PermissionError(f"n8n workflow '{workflow_id}' is not in agent allowed_workflows")
            if policy is not None and not policy.enabled:
                raise PermissionError(f"n8n workflow '{workflow_id}' is disabled by agent policy")
            effective_risk = (policy.risk_level if policy is not None else risk_level).lower()
            needs_human = effective_risk in HIGH_RISK_LEVELS or (policy is not None and policy.requires_human_approval)
            if needs_human and not plan.approved:
                raise PermissionError(f"High-risk n8n workflow '{workflow_id}' requires explicit approval")
            if self.n8n_bridge is None:
                raise RuntimeError("N8NBridge is not configured")
            trig = self.n8n_bridge.trigger_workflow_async(
                tenant_id=plan.tenant_id,
                workflow_id=workflow_id,
                payload=dict(resolved_params.get("payload") or {}),
                agent_id=plan.agent_id,
            )
            if inspect.isawaitable(trig):
                trig = await trig
            return trig if isinstance(trig, dict) else {"result": trig}

        if stype == StepType.MEMORY_OP.value:
            if self.memory_store is None:
                raise RuntimeError("AgentMemoryStore is not configured")
            op = str(resolved_params.get("op") or "put").lower()
            ns = str(resolved_params.get("namespace") or "session_notes")
            key = str(resolved_params.get("key") or f"note_{plan.session_id}")
            if op == "put":
                res = self.memory_store.put(
                    tenant_id=plan.tenant_id,
                    agent_id=plan.agent_id,
                    namespace=ns,
                    key=key,
                    value=resolved_params.get("value"),
                )
            elif op == "get":
                res = self.memory_store.get(
                    tenant_id=plan.tenant_id,
                    agent_id=plan.agent_id,
                    namespace=ns,
                    key=key,
                )
            elif op == "list":
                res = self.memory_store.list_entries(
                    tenant_id=plan.tenant_id,
                    agent_id=plan.agent_id,
                    namespace=ns,
                )
            else:
                raise ValueError(f"Unsupported memory_op '{op}'")
            if inspect.isawaitable(res):
                res = await res
            if dataclasses.is_dataclass(res):
                res_data: Any = dataclasses.asdict(res)
            elif isinstance(res, list):
                res_data = [dataclasses.asdict(item) if dataclasses.is_dataclass(item) else item for item in res]
            else:
                res_data = res
            return {"op": op, "namespace": ns, "key": key, "data": res_data}

        raise ValueError(f"Unsupported step_type '{stype}'")

    async def execute_plan(
        self,
        *,
        tenant_id: str,
        plan_id: str,
        cost_limit_usd: Optional[float] = None,
        authorized_config: Optional[AuthorizedAgentConfig] = None,
        request_token: Optional[str] = None,
    ) -> ExecutionPlan:
        plan = await self.resume_or_get_plan(tenant_id, plan_id)
        if plan is None:
            raise KeyError(f"Plan '{plan_id}' not found")

        if plan.status == PlanStatus.UNKNOWN.value:
            raise RuntimeError(
                f"Plan '{plan_id}' is in UNKNOWN state and requires reconciliation before re-dispatch"
            )
        if plan.status == PlanStatus.CANCELLED.value:
            raise ValueError(f"Plan '{plan_id}' was cancelled and cannot execute")
        if plan.status == PlanStatus.COMPLETED.value:
            return plan

        if plan.requires_approval and not plan.approved:
            plan.status = PlanStatus.AWAITING_APPROVAL.value
            await self._persist_plan_snapshot(plan)
            return plan

        if cost_limit_usd is not None and plan.estimated_cost_usd > float(cost_limit_usd):
            plan.status = PlanStatus.FAILED.value
            plan.error = f"Plan cost ${plan.estimated_cost_usd:.4f} exceeds limit ${float(cost_limit_usd):.4f}"
            await self._persist_plan_snapshot(plan)
            raise ValueError(plan.error)

        if authorized_config is None and self.model_repo is not None and hasattr(self.model_repo, "get_agent"):
            try:
                authorized_config = resolve_authorized_agent_config(
                    tenant_id=tenant_id,
                    agent_id=plan.agent_id,
                    model_repo=self.model_repo,
                    model_manager=self.model_manager,
                    strict_mode=self.strict_mode,
                    require_voice_certified=False,
                )
            except AgentConfigurationError as exc:
                raise PermissionError(str(exc)) from exc

        if plan.status == PlanStatus.FAILED.value:
            plan.attempt += 1
            plan.error = None
            await self._register_execution_record(
                plan,
                exec_id=self._exec_id(plan.plan_id, plan.attempt),
                requires_human_approval=False,
                request_token=request_token,
            )

        exec_id = self._exec_id(plan.plan_id, plan.attempt)
        nonce: Optional[str] = None
        if self.model_repo is not None:
            nonce_res = self.model_repo.start_tool_execution_fenced(tenant_id, exec_id)
            nonce = await nonce_res if inspect.isawaitable(nonce_res) else nonce_res
            plan.fencing_nonce = nonce

        plan.status = PlanStatus.RUNNING.value
        await self._persist_plan_snapshot(plan)

        ordered_steps = _topological_order(plan.steps)
        step_results: Dict[str, Dict[str, Any]] = {
            s.step_id: s.result for s in ordered_steps if s.status == StepStatus.COMPLETED.value and s.result is not None
        }

        try:
            for step in ordered_steps:
                if step.status == StepStatus.COMPLETED.value:
                    continue
                if step.status == StepStatus.UNKNOWN.value:
                    raise _AmbiguousStepError(f"Step '{step.step_id}' is in UNKNOWN state")

                step.status = StepStatus.RUNNING.value
                step.started_at = _utc_now_iso()
                resolved_params = _resolve_param_refs(step.params, step_results)
                result = await self._run_step(plan, step, resolved_params, authorized_config)
                step.result = result
                step.status = StepStatus.COMPLETED.value
                step.completed_at = _utc_now_iso()
                step_results[step.step_id] = result
                await self._persist_plan_snapshot(plan)

            plan.status = PlanStatus.COMPLETED.value
            plan.final_output = step_results.get(ordered_steps[-1].step_id) if ordered_steps else {}
            await self._persist_plan_snapshot(plan)

            if self.model_repo is not None:
                commit_res = self.model_repo.commit_tool_execution(
                    tenant_id,
                    exec_id,
                    plan.to_dict(),
                    expected_nonce=nonce,
                )
                if inspect.isawaitable(commit_res):
                    await commit_res
            return plan

        except _AmbiguousStepError as exc:
            for s in ordered_steps:
                if s.status == StepStatus.RUNNING.value:
                    s.status = StepStatus.UNKNOWN.value
                    s.error = str(exc)
            plan.status = PlanStatus.UNKNOWN.value
            plan.error = str(exc)
            await self._persist_plan_snapshot(plan)
            if self.model_repo is not None:
                fail_res = self.model_repo.fail_tool_execution(
                    tenant_id,
                    exec_id,
                    error_details=str(exc),
                    is_ambiguous=True,
                    expected_nonce=nonce,
                )
                if inspect.isawaitable(fail_res):
                    await fail_res
            return plan

        except Exception as exc:
            for s in ordered_steps:
                if s.status == StepStatus.RUNNING.value:
                    s.status = StepStatus.FAILED.value
                    s.error = str(exc)
            plan.status = PlanStatus.FAILED.value
            plan.error = str(exc)
            await self._persist_plan_snapshot(plan)
            if self.model_repo is not None:
                fail_res = self.model_repo.fail_tool_execution(
                    tenant_id,
                    exec_id,
                    error_details=str(exc),
                    is_ambiguous=False,
                    expected_nonce=nonce,
                )
                if inspect.isawaitable(fail_res):
                    await fail_res
            return plan


class _AmbiguousStepError(RuntimeError):
    def __init__(self, message: str, raw: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.raw = raw or {}

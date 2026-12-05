"""
Tenant-Scoped Multi-Agent Orchestration (Phase 5).

Builds on Nexus's `resolve_authorized_agent_config`, `ModelManager`,
`model_repo`, and approval/UNKNOWN governance to support bounded
parent -> specialist -> optional independent reviewer delegation.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from .agent_config import AgentConfigurationError, AuthorizedAgentConfig, resolve_authorized_agent_config


class DelegationError(RuntimeError):
    """Base error for multi-agent delegation policy or execution failures."""


class DelegationCycleOrDepthError(DelegationError):
    """Raised when delegation exceeds max_depth or forms a cycle."""


class DelegationApprovalRequiredError(DelegationError):
    """Raised when a delegated task requires explicit human approval."""


class DelegationBudgetExceededError(DelegationError):
    """Raised when token or USD cost budgets are exceeded."""


class DelegationStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class SpecialistOutput:
    summary: str
    evidence: List[str] = field(default_factory=list)
    artifacts: Dict[str, Any] = field(default_factory=dict)
    tokens_used: int = 0
    cost_usd: float = 0.0
    model_id: str = ""
    raw_status: str = "COMPLETED"


@dataclass
class DelegationRecord:
    delegation_id: str
    tenant_id: str
    parent_agent_id: str
    specialist_agent_id: str
    reviewer_agent_id: Optional[str]
    idempotency_key: str
    depth: int
    status: DelegationStatus = DelegationStatus.PENDING
    requires_approval: bool = False
    approved: bool = False
    specialist_output: Optional[SpecialistOutput] = None
    review_passed: Optional[bool] = None
    review_notes: str = ""
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


SpecialistExecutor = Callable[
    [AuthorizedAgentConfig, str, Dict[str, Any]],
    Awaitable[SpecialistOutput],
]

ReviewerExecutor = Callable[
    [AuthorizedAgentConfig, str, SpecialistOutput],
    Awaitable[Tuple[bool, str]],
]


def validate_specialist_output(output: SpecialistOutput) -> Tuple[bool, str]:
    """Parent-side validation of specialist structured result & evidence."""
    if not (output.summary or "").strip():
        return False, "Specialist output missing non-empty summary."
    if not output.evidence:
        return False, "Specialist output missing supporting evidence."
    if output.tokens_used < 0 or output.cost_usd < 0:
        return False, "Specialist output reported negative usage/cost."
    return True, "ok"


class MultiAgentOrchestrator:
    """
    Bounded, tenant-isolated multi-agent orchestrator.
    ModelManager remains the single model routing and usage accounting authority.
    """

    def __init__(
        self,
        *,
        model_repo: Any,
        model_manager: Optional[Any] = None,
        specialist_executor: SpecialistExecutor,
        reviewer_executor: Optional[ReviewerExecutor] = None,
        max_concurrency: int = 4,
        max_depth: int = 3,
        strict_mode: bool = False,
    ) -> None:
        self.model_repo = model_repo
        self.model_manager = model_manager
        self.specialist_executor = specialist_executor
        self.reviewer_executor = reviewer_executor
        self.max_concurrency = max(1, int(max_concurrency))
        self.max_depth = max(1, int(max_depth))
        self.strict_mode = bool(strict_mode)
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._records: Dict[Tuple[str, str], DelegationRecord] = {}
        self._idempotency_index: Dict[Tuple[str, str], str] = {}
        self._usage_by_agent: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._group_usage: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _has_durable_repo(self) -> bool:
        return (
            self.model_repo is not None
            and hasattr(self.model_repo, "register_tool_execution")
            and hasattr(self.model_repo, "start_tool_execution_fenced")
            and hasattr(self.model_repo, "commit_tool_execution")
        )

    @staticmethod
    def _durable_exec_id(idempotency_key: str) -> str:
        return f"del:{idempotency_key.strip()}"

    def reconstruct_delegation(self, *, tenant_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        """Reconstructs durable delegation outcome from model_repo after process restart."""
        if self.model_repo is not None and hasattr(self.model_repo, "get_tool_execution_record"):
            return self.model_repo.get_tool_execution_record(
                tenant_id, self._durable_exec_id(idempotency_key)
            )
        return None

    def get_agent_usage(self, *, tenant_id: str, agent_id: str) -> Dict[str, Any]:
        return dict(
            self._usage_by_agent.get(
                (tenant_id, agent_id),
                {"tokens_used": 0, "cost_usd": 0.0, "delegations": 0},
            )
        )

    def _attribute_usage(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        model_id: str,
        tokens_used: int,
        cost_usd: float,
    ) -> None:
        key = (tenant_id, agent_id)
        cur = self._usage_by_agent.setdefault(
            key, {"tokens_used": 0, "cost_usd": 0.0, "delegations": 0}
        )
        cur["tokens_used"] += int(tokens_used)
        cur["cost_usd"] = round(float(cur["cost_usd"]) + float(cost_usd), 8)
        cur["delegations"] += 1

        if self.model_repo is not None and hasattr(self.model_repo, "record_usage_event"):
            self.model_repo.record_usage_event(
                tenant_id=tenant_id,
                agent_id=agent_id,
                model_id=model_id,
                tokens_used=int(tokens_used),
                cost_usd=float(cost_usd),
            )

    def approve_delegation(self, *, tenant_id: str, delegation_id: str) -> DelegationRecord:
        rec = self._records.get((tenant_id, delegation_id))
        if rec is None:
            raise KeyError(f"Delegation '{delegation_id}' not found for tenant '{tenant_id}'.")
        if rec.status == DelegationStatus.UNKNOWN:
            raise DelegationError(
                f"Delegation '{delegation_id}' is UNKNOWN and cannot be re-dispatched."
            )
        rec.approved = True
        if rec.status == DelegationStatus.AWAITING_APPROVAL:
            rec.status = DelegationStatus.PENDING
        rec.updated_at = time.time()
        return rec

    async def delegate_task(
        self,
        *,
        tenant_id: str,
        parent_agent_id: str,
        specialist_agent_id: str,
        task_prompt: str,
        idempotency_key: str,
        reviewer_agent_id: Optional[str] = None,
        call_stack: Sequence[str] = (),
        timeout_seconds: float = 15.0,
        max_tokens: int = 4096,
        max_cost_usd: float = 0.25,
        budget_group_id: Optional[str] = None,
        aggregate_max_tokens: Optional[int] = None,
        aggregate_max_cost_usd: Optional[float] = None,
        requires_approval: bool = False,
        approved: bool = False,
        context: Optional[Dict[str, Any]] = None,
    ) -> DelegationRecord:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise AgentConfigurationError("Authenticated tenant_id is required.")

        # Idempotency & UNKNOWN no-redispatch check (in-memory + durable repo)
        existing_id = self._idempotency_index.get((clean_tenant, idempotency_key))
        if existing_id is not None:
            existing = self._records[(clean_tenant, existing_id)]
            if existing.status == DelegationStatus.UNKNOWN:
                raise DelegationError(
                    f"Delegation '{existing_id}' ended in UNKNOWN state; duplicate dispatch blocked."
                )
            return existing

        if self._has_durable_repo() and hasattr(self.model_repo, "get_tool_execution_record"):
            durable_rec = self.model_repo.get_tool_execution_record(
                clean_tenant, self._durable_exec_id(idempotency_key)
            )
            if durable_rec is not None:
                d_status = str(durable_rec.get("status") or "").upper()
                if d_status == "UNKNOWN":
                    raise DelegationError(
                        f"Delegation '{idempotency_key}' ended in durable UNKNOWN state; duplicate dispatch blocked."
                    )
                if d_status == "COMMITTED":
                    raw_payload = durable_rec.get("result_payload") or durable_rec.get("result") or {}
                    if isinstance(raw_payload, str):
                        import json
                        res_payload = json.loads(raw_payload)
                    else:
                        res_payload = raw_payload
                    return DelegationRecord(
                        delegation_id=self._durable_exec_id(idempotency_key),
                        tenant_id=clean_tenant,
                        parent_agent_id=parent_agent_id,
                        specialist_agent_id=specialist_agent_id,
                        reviewer_agent_id=reviewer_agent_id,
                        idempotency_key=idempotency_key,
                        depth=len(call_stack) + 1,
                        status=DelegationStatus.COMPLETED,
                        approved=True,
                        specialist_output=SpecialistOutput(
                            summary=str(res_payload.get("summary") or ""),
                            evidence=list(res_payload.get("evidence") or []),
                            tokens_used=int(res_payload.get("tokens_used") or 0),
                            cost_usd=float(res_payload.get("cost_usd") or 0.0),
                            model_id=str(res_payload.get("model_id") or ""),
                        ),
                        review_passed=res_payload.get("review_passed"),
                        review_notes=str(res_payload.get("review_notes") or ""),
                    )

        depth = len(call_stack) + 1
        if depth > self.max_depth:
            raise DelegationCycleOrDepthError(
                f"Delegation depth {depth} exceeds max_depth={self.max_depth}."
            )
        if specialist_agent_id in call_stack or specialist_agent_id == parent_agent_id:
            raise DelegationCycleOrDepthError(
                f"Delegation cycle detected for specialist '{specialist_agent_id}'."
            )

        # Resolve parent and specialist strictly within authenticated tenant_id
        resolve_authorized_agent_config(
            tenant_id=clean_tenant,
            agent_id=parent_agent_id,
            model_repo=self.model_repo,
            model_manager=self.model_manager,
            strict_mode=self.strict_mode,
            require_voice_certified=False,
        )
        specialist_cfg = resolve_authorized_agent_config(
            tenant_id=clean_tenant,
            agent_id=specialist_agent_id,
            model_repo=self.model_repo,
            model_manager=self.model_manager,
            strict_mode=self.strict_mode,
            require_voice_certified=False,
        )

        # Check specialist's own risk policy if configured
        vc = specialist_cfg.voice_config or {}
        effective_requires_approval = bool(requires_approval or vc.get("requires_approval", False))

        delegation_id = self._durable_exec_id(idempotency_key) if self._has_durable_repo() else f"del_{uuid.uuid4().hex[:12]}"
        if self._has_durable_repo():
            self.model_repo.register_tool_execution(
                clean_tenant,
                delegation_id,
                "agent.delegate",
                {
                    "parent_agent_id": parent_agent_id,
                    "specialist_agent_id": specialist_agent_id,
                    "task_prompt": task_prompt,
                },
                requires_human_approval=False,
                agent_id=specialist_agent_id,
            )
        rec = DelegationRecord(
            delegation_id=delegation_id,
            tenant_id=clean_tenant,
            parent_agent_id=parent_agent_id,
            specialist_agent_id=specialist_agent_id,
            reviewer_agent_id=reviewer_agent_id,
            idempotency_key=idempotency_key,
            depth=depth,
            requires_approval=effective_requires_approval,
            approved=approved or not effective_requires_approval,
        )
        self._records[(clean_tenant, delegation_id)] = rec
        self._idempotency_index[(clean_tenant, idempotency_key)] = delegation_id

        if effective_requires_approval and not approved:
            rec.status = DelegationStatus.AWAITING_APPROVAL
            rec.updated_at = time.time()
            raise DelegationApprovalRequiredError(
                f"Delegation '{delegation_id}' to '{specialist_agent_id}' requires human approval."
            )

        rec.status = DelegationStatus.RUNNING
        rec.updated_at = time.time()
        fencing_nonce: Optional[str] = None
        if self._has_durable_repo():
            fencing_nonce = self.model_repo.start_tool_execution_fenced(clean_tenant, delegation_id)

        try:
            async with self._semaphore:
                output = await asyncio.wait_for(
                    self.specialist_executor(
                        specialist_cfg,
                        task_prompt,
                        dict(context or {}),
                    ),
                    timeout=max(0.1, float(timeout_seconds)),
                )
        except asyncio.CancelledError:
            rec.status = DelegationStatus.CANCELLED
            rec.error = "delegation_cancelled"
            rec.updated_at = time.time()
            if self._has_durable_repo() and hasattr(self.model_repo, "fail_tool_execution"):
                self.model_repo.fail_tool_execution(
                    clean_tenant, delegation_id, rec.error, is_ambiguous=False, expected_nonce=fencing_nonce
                )
            raise
        except asyncio.TimeoutError:
            rec.status = DelegationStatus.UNKNOWN
            rec.error = f"timeout_unknown:{timeout_seconds}s"
            rec.updated_at = time.time()
            if self._has_durable_repo() and hasattr(self.model_repo, "fail_tool_execution"):
                self.model_repo.fail_tool_execution(
                    clean_tenant, delegation_id, rec.error, is_ambiguous=True, expected_nonce=fencing_nonce
                )
            return rec
        except Exception as exc:
            rec.status = DelegationStatus.FAILED
            rec.error = str(exc)
            rec.updated_at = time.time()
            if self._has_durable_repo() and hasattr(self.model_repo, "fail_tool_execution"):
                self.model_repo.fail_tool_execution(
                    clean_tenant, delegation_id, rec.error, is_ambiguous=False, expected_nonce=fencing_nonce
                )
            return rec

        if output.raw_status.upper() == "UNKNOWN":
            rec.status = DelegationStatus.UNKNOWN
            rec.specialist_output = output
            rec.error = "specialist_returned_unknown"
            rec.updated_at = time.time()
            return rec

        # Re-verify specialist & parent were not revoked or disabled mid-delegation
        resolve_authorized_agent_config(
            tenant_id=clean_tenant,
            agent_id=parent_agent_id,
            model_repo=self.model_repo,
            model_manager=self.model_manager,
            strict_mode=self.strict_mode,
            require_voice_certified=False,
        )
        resolve_authorized_agent_config(
            tenant_id=clean_tenant,
            agent_id=specialist_agent_id,
            model_repo=self.model_repo,
            model_manager=self.model_manager,
            strict_mode=self.strict_mode,
            require_voice_certified=False,
        )

        self._attribute_usage(
            tenant_id=clean_tenant,
            agent_id=specialist_agent_id,
            model_id=output.model_id or specialist_cfg.model_id,
            tokens_used=output.tokens_used,
            cost_usd=output.cost_usd,
        )

        if output.tokens_used > max_tokens or output.cost_usd > max_cost_usd:
            rec.status = DelegationStatus.FAILED
            rec.specialist_output = output
            rec.error = (
                f"Budget exceeded: tokens={output.tokens_used}/{max_tokens}, "
                f"cost=${output.cost_usd:.4f}/${max_cost_usd:.4f}"
            )
            rec.updated_at = time.time()
            raise DelegationBudgetExceededError(rec.error)

        if budget_group_id is not None:
            g_key = (clean_tenant, budget_group_id)
            g_cur = self._group_usage.setdefault(g_key, {"tokens_used": 0, "cost_usd": 0.0})
            g_cur["tokens_used"] += int(output.tokens_used)
            g_cur["cost_usd"] = round(float(g_cur["cost_usd"]) + float(output.cost_usd), 8)
            if aggregate_max_tokens is not None and g_cur["tokens_used"] > aggregate_max_tokens:
                rec.status = DelegationStatus.FAILED
                rec.error = f"Aggregate token budget exceeded for '{budget_group_id}'."
                rec.updated_at = time.time()
                raise DelegationBudgetExceededError(rec.error)
            if aggregate_max_cost_usd is not None and g_cur["cost_usd"] > aggregate_max_cost_usd:
                rec.status = DelegationStatus.FAILED
                rec.error = f"Aggregate cost budget exceeded for '{budget_group_id}'."
                rec.updated_at = time.time()
                raise DelegationBudgetExceededError(rec.error)

        valid, reason = validate_specialist_output(output)
        if not valid:
            rec.status = DelegationStatus.FAILED
            rec.specialist_output = output
            rec.error = f"Validation failed: {reason}"
            rec.updated_at = time.time()
            return rec

        if reviewer_agent_id:
            if reviewer_agent_id == specialist_agent_id:
                rec.status = DelegationStatus.FAILED
                rec.error = "Independent reviewer must be distinct from specialist agent."
                rec.updated_at = time.time()
                return rec
            reviewer_cfg = resolve_authorized_agent_config(
                tenant_id=clean_tenant,
                agent_id=reviewer_agent_id,
                model_repo=self.model_repo,
                model_manager=self.model_manager,
                strict_mode=self.strict_mode,
                require_voice_certified=False,
            )
            if self.reviewer_executor is None:
                rec.status = DelegationStatus.FAILED
                rec.error = "Reviewer requested but no reviewer_executor configured."
                rec.updated_at = time.time()
                return rec
            passed, notes = await asyncio.wait_for(
                self.reviewer_executor(reviewer_cfg, task_prompt, output),
                timeout=max(0.1, float(timeout_seconds)),
            )
            rec.review_passed = bool(passed)
            rec.review_notes = notes
            if not passed:
                rec.status = DelegationStatus.FAILED
                rec.specialist_output = output
                rec.error = f"Reviewer rejected output: {notes}"
                rec.updated_at = time.time()
                return rec

        rec.specialist_output = output
        rec.status = DelegationStatus.COMPLETED
        rec.updated_at = time.time()
        if self._has_durable_repo():
            self.model_repo.commit_tool_execution(
                clean_tenant,
                delegation_id,
                {
                    "summary": output.summary,
                    "evidence": output.evidence,
                    "tokens_used": output.tokens_used,
                    "cost_usd": output.cost_usd,
                    "model_id": output.model_id or specialist_cfg.model_id,
                    "review_passed": rec.review_passed,
                    "review_notes": rec.review_notes,
                },
                expected_nonce=fencing_nonce,
            )
        return rec

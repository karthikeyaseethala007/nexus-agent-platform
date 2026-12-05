"""
Per-Agent Workspace Boundaries, Persistent Memory, and Bounded Task Scheduling
(Phase 2: Selective AnyModelBot Integration for Nexus).

Reuses Nexus's tenant isolation, approval enforcement, and repository patterns
without introducing external gateways or separate credential stores.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


class WorkspaceViolationError(PermissionError):
    """Raised when an operation attempts to escape a tenant/agent workspace boundary."""


class WorkspaceApprovalRequiredError(PermissionError):
    """Raised when a sensitive or out-of-workspace operation requires human approval."""

    def __init__(self, message: str, *, action: str, target_path: str, risk_level: str = "high"):
        super().__init__(message)
        self.action = action
        self.target_path = target_path
        self.risk_level = risk_level


_SENSITIVE_ACTIONS = frozenset({"write", "delete", "mkdir", "move", "execute", "chmod"})
_SAFE_READ_ACTIONS = frozenset({"read", "list", "stat", "exists"})
_BLOCKED_SYSTEM_PREFIXES = (
    "/etc",
    "/var/run",
    "/proc",
    "/sys",
    "/dev",
    "/root",
    "/System",
    "/private/etc",
)


def _sanitize_segment(value: str, label: str) -> str:
    clean = (value or "").strip()
    if not clean or not re.fullmatch(r"[A-Za-z0-9._-]+", clean) or clean in (".", ".."):
        raise WorkspaceViolationError(f"Invalid {label} for workspace isolation: '{value}'.")
    return clean


@dataclass(frozen=True)
class WorkspaceOperationDecision:
    allowed: bool
    requires_approval: bool
    resolved_path: str
    within_workspace: bool
    risk_level: str
    reason: str = ""


class AgentWorkspace:
    """
    Enforces per-(tenant_id, agent_id) filesystem workspace boundaries.

    - Canonicalizes paths via Path.resolve() to defeat '..' and symlink escapes.
    - Blocks sensitive OS system directories unconditionally.
    - Requires explicit human approval for mutating operations or out-of-workspace access.
    """

    def __init__(
        self,
        *,
        base_root: str | Path,
        tenant_id: str,
        agent_id: str,
        allow_read_only_outside: bool = False,
    ) -> None:
        self.tenant_id = _sanitize_segment(tenant_id, "tenant_id")
        self.agent_id = _sanitize_segment(agent_id, "agent_id")
        self.base_root = Path(base_root).resolve()
        self.workspace_root = (self.base_root / self.tenant_id / self.agent_id).resolve()
        self.allow_read_only_outside = bool(allow_read_only_outside)

    def ensure_root(self) -> Path:
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        return self.workspace_root

    def _is_within(self, candidate: Path, root: Path) -> bool:
        try:
            candidate.relative_to(root)
            return True
        except ValueError:
            return False

    def evaluate_operation(
        self,
        action: str,
        target_path: str | Path,
        *,
        approved: bool = False,
    ) -> WorkspaceOperationDecision:
        norm_action = (action or "").strip().lower()
        if norm_action not in _SAFE_READ_ACTIONS and norm_action not in _SENSITIVE_ACTIONS:
            raise WorkspaceViolationError(f"Unsupported workspace action '{action}'.")

        raw = Path(target_path)
        candidate = (
            raw.resolve()
            if raw.is_absolute()
            else (self.workspace_root / raw).resolve()
        )
        candidate_str = str(candidate)

        for blocked in _BLOCKED_SYSTEM_PREFIXES:
            if candidate_str == blocked or candidate_str.startswith(blocked + "/"):
                raise WorkspaceViolationError(
                    f"Access to protected system path '{candidate_str}' is prohibited."
                )

        within = self._is_within(candidate, self.workspace_root)
        if not within:
            if norm_action in _SENSITIVE_ACTIONS or not self.allow_read_only_outside:
                if not approved:
                    return WorkspaceOperationDecision(
                        allowed=False,
                        requires_approval=True,
                        resolved_path=candidate_str,
                        within_workspace=False,
                        risk_level="high",
                        reason="Out-of-workspace access requires explicit human approval.",
                    )
            return WorkspaceOperationDecision(
                allowed=True,
                requires_approval=False,
                resolved_path=candidate_str,
                within_workspace=False,
                risk_level="medium",
                reason="Approved or read-only-allowed external path.",
            )

        if norm_action in _SENSITIVE_ACTIONS and not approved:
            return WorkspaceOperationDecision(
                allowed=False,
                requires_approval=True,
                resolved_path=candidate_str,
                within_workspace=True,
                risk_level="medium",
                reason=f"Mutating workspace action '{norm_action}' requires human approval.",
            )

        return WorkspaceOperationDecision(
            allowed=True,
            requires_approval=False,
            resolved_path=candidate_str,
            within_workspace=True,
            risk_level="low",
            reason="Permitted within agent workspace.",
        )

    def resolve_safe_path(
        self,
        action: str,
        target_path: str | Path,
        *,
        approved: bool = False,
    ) -> Path:
        decision = self.evaluate_operation(action, target_path, approved=approved)
        if decision.requires_approval and not approved:
            raise WorkspaceApprovalRequiredError(
                decision.reason,
                action=action,
                target_path=decision.resolved_path,
                risk_level=decision.risk_level,
            )
        if not decision.allowed:
            raise WorkspaceViolationError(decision.reason or "Workspace operation denied.")
        return Path(decision.resolved_path)


@dataclass
class AgentMemoryEntry:
    tenant_id: str
    agent_id: str
    namespace: str
    key: str
    value: Any
    updated_at: float
    expires_at: Optional[float] = None
    source: str = "agent"

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.expires_at is None:
            return False
        return (time.time() if now is None else now) >= self.expires_at


class AgentMemoryStore:
    """
    Tenant- and agent-scoped persistent memory store.

    Delegates persistence to `model_repo` when it exposes memory hooks
    (`upsert_agent_memory` / `get_agent_memory` / `list_agent_memory`),
    and maintains an isolated in-memory backing map for offline/unit execution.
    """

    def __init__(self, model_repo: Optional[Any] = None) -> None:
        self._repo = model_repo
        self._lock = threading.RLock()
        self._entries: Dict[Tuple[str, str, str, str], AgentMemoryEntry] = {}

    @staticmethod
    def _validate_scope(tenant_id: str, agent_id: str, namespace: str, key: str) -> Tuple[str, str, str, str]:
        t = (tenant_id or "").strip()
        a = (agent_id or "").strip()
        ns = (namespace or "default").strip()
        k = (key or "").strip()
        if not t or not a or not k:
            raise ValueError("tenant_id, agent_id, and key are required for agent memory.")
        return t, a, ns, k

    def put(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        key: str,
        value: Any,
        namespace: str = "default",
        ttl_seconds: Optional[float] = None,
        source: str = "agent",
    ) -> AgentMemoryEntry:
        scope = self._validate_scope(tenant_id, agent_id, namespace, key)
        now = time.time()
        expires_at = (now + float(ttl_seconds)) if ttl_seconds and ttl_seconds > 0 else None
        entry = AgentMemoryEntry(
            tenant_id=scope[0],
            agent_id=scope[1],
            namespace=scope[2],
            key=scope[3],
            value=value,
            updated_at=now,
            expires_at=expires_at,
            source=source,
        )
        if self._repo is not None and hasattr(self._repo, "upsert_agent_memory"):
            self._repo.upsert_agent_memory(
                tenant_id=entry.tenant_id,
                agent_id=entry.agent_id,
                namespace=entry.namespace,
                key=entry.key,
                value=entry.value,
                expires_at=entry.expires_at,
                source=entry.source,
            )
        self._entries[scope] = entry
        return entry

    def get(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        key: str,
        namespace: str = "default",
    ) -> Optional[AgentMemoryEntry]:
        scope = self._validate_scope(tenant_id, agent_id, namespace, key)
        if self._repo is not None and hasattr(self._repo, "get_agent_memory"):
            rec = self._repo.get_agent_memory(
                tenant_id=scope[0],
                agent_id=scope[1],
                namespace=scope[2],
                key=scope[3],
            )
            if rec is not None:
                entry = AgentMemoryEntry(
                    tenant_id=scope[0],
                    agent_id=scope[1],
                    namespace=scope[2],
                    key=scope[3],
                    value=rec.get("value"),
                    updated_at=float(rec.get("updated_at") or time.time()),
                    expires_at=rec.get("expires_at"),
                    source=str(rec.get("source") or "postgres"),
                )
                if not entry.is_expired():
                    return entry
                return None

        entry = self._entries.get(scope)
        if entry is None or entry.is_expired():
            self._entries.pop(scope, None)
            return None
        return entry

    def list_entries(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        namespace: Optional[str] = None,
    ) -> List[AgentMemoryEntry]:
        t = (tenant_id or "").strip()
        a = (agent_id or "").strip()
        if not t or not a:
            raise ValueError("tenant_id and agent_id are required.")
        if self._repo is not None and hasattr(self._repo, "list_agent_memory"):
            rows = self._repo.list_agent_memory(tenant_id=t, agent_id=a, namespace=namespace)
            return [
                AgentMemoryEntry(
                    tenant_id=t,
                    agent_id=a,
                    namespace=str(r.get("namespace") or "default"),
                    key=str(r.get("key") or ""),
                    value=r.get("value"),
                    updated_at=float(r.get("updated_at") or time.time()),
                    expires_at=r.get("expires_at"),
                    source=str(r.get("source") or "postgres"),
                )
                for r in (rows or [])
            ]
        now = time.time()
        out: List[AgentMemoryEntry] = []
        expired_keys: List[Tuple[str, str, str, str]] = []
        for scope, entry in self._entries.items():
            if scope[0] != t or scope[1] != a:
                continue
            if namespace is not None and scope[2] != namespace.strip():
                continue
            if entry.is_expired(now):
                expired_keys.append(scope)
                continue
            out.append(entry)
        for k in expired_keys:
            self._entries.pop(k, None)
        return sorted(out, key=lambda e: (e.namespace, e.key))

    def delete(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        key: str,
        namespace: str = "default",
    ) -> bool:
        scope = self._validate_scope(tenant_id, agent_id, namespace, key)
        removed = self._entries.pop(scope, None) is not None
        repo_removed = False
        if self._repo is not None and hasattr(self._repo, "delete_agent_memory"):
            repo_removed = bool(
                self._repo.delete_agent_memory(
                    tenant_id=scope[0],
                    agent_id=scope[1],
                    namespace=scope[2],
                    key=scope[3],
                )
            )
        return bool(repo_removed or removed)


class TaskRunStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


@dataclass
class ScheduledTaskDefinition:
    task_def_id: str
    tenant_id: str
    agent_id: str
    name: str
    prompt: str
    interval_seconds: Optional[float] = None
    cron_expr: Optional[str] = None
    enabled: bool = False
    requires_approval: bool = False
    max_cost_usd: float = 0.25
    next_run_at: float = field(default_factory=time.time)


@dataclass
class BackgroundTaskRecord:
    task_id: str
    tenant_id: str
    agent_id: str
    task_def_id: Optional[str]
    idempotency_key: str
    status: TaskRunStatus = TaskRunStatus.PENDING
    requires_approval: bool = False
    approved: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class AgentTaskScheduler:
    """
    Bounded, tenant-scoped scheduled & background task coordinator.

    Enforces:
    - Idempotent task submission (no duplicate dispatch on UNKNOWN).
    - Explicit approval gate when `requires_approval=True`.
    - Strict tenant isolation on discovery, execution, and cancellation.
    """

    def __init__(self, *, max_concurrent_per_tenant: int = 4, model_repo: Optional[Any] = None) -> None:
        self.max_concurrent_per_tenant = max(1, int(max_concurrent_per_tenant))
        self._model_repo = model_repo
        self._lock = threading.RLock()
        self._definitions: Dict[Tuple[str, str], ScheduledTaskDefinition] = {}
        self._tasks: Dict[Tuple[str, str], BackgroundTaskRecord] = {}
        self._idempotency_index: Dict[Tuple[str, str], str] = {}
        self._shutting_down = False

    def _has_durable_repo(self) -> bool:
        return (
            self._model_repo is not None
            and hasattr(self._model_repo, "register_tool_execution")
            and hasattr(self._model_repo, "start_tool_execution_fenced")
            and hasattr(self._model_repo, "commit_tool_execution")
        )

    @staticmethod
    def _durable_exec_id(idempotency_key: str) -> str:
        return f"bgt:{idempotency_key.strip()}"

    def get_durable_task_record(self, *, tenant_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        if self._model_repo is not None and hasattr(self._model_repo, "get_tool_execution_record"):
            return self._model_repo.get_tool_execution_record(
                tenant_id, self._durable_exec_id(idempotency_key)
            )
        return None

    def register_schedule(self, definition: ScheduledTaskDefinition) -> ScheduledTaskDefinition:
        if not definition.tenant_id.strip() or not definition.agent_id.strip():
            raise ValueError("tenant_id and agent_id are required.")
        if definition.interval_seconds is not None and definition.interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive.")
        if not definition.interval_seconds and not (definition.cron_expr or "").strip():
            raise ValueError("Either interval_seconds or cron_expr is required.")
        self._definitions[(definition.tenant_id, definition.task_def_id)] = definition
        return definition

    def list_schedules(self, tenant_id: str, *, agent_id: Optional[str] = None) -> List[ScheduledTaskDefinition]:
        return [
            d
            for (t, _), d in self._definitions.items()
            if t == tenant_id and (agent_id is None or d.agent_id == agent_id)
        ]

    def submit_background_task(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        idempotency_key: str,
        task_def_id: Optional[str] = None,
        requires_approval: bool = False,
    ) -> BackgroundTaskRecord:
        t = (tenant_id or "").strip()
        a = (agent_id or "").strip()
        idem = (idempotency_key or "").strip()
        if not t or not a or not idem:
            raise ValueError("tenant_id, agent_id, and idempotency_key are required.")

        existing_id = self._idempotency_index.get((t, idem))
        if existing_id is not None:
            return self._tasks[(t, existing_id)]

        if self._has_durable_repo():
            exec_id = self._durable_exec_id(idem)
            # Register intent in durable PostgreSQL/repository ledger (raises on EXECUTING or UNKNOWN)
            self._model_repo.register_tool_execution(
                t,
                exec_id,
                "agent.background_task",
                {"agent_id": a, "task_def_id": task_def_id},
                requires_human_approval=requires_approval,
                agent_id=a,
            )

        active_count = sum(
            1
            for (rt, _), rec in self._tasks.items()
            if rt == t and rec.status == TaskRunStatus.RUNNING
        )
        if active_count >= self.max_concurrent_per_tenant:
            raise RuntimeError(
                f"Tenant '{t}' reached max concurrent background tasks ({self.max_concurrent_per_tenant})."
            )

        task_id = self._durable_exec_id(idem) if self._has_durable_repo() else f"bgt_{uuid.uuid4().hex[:12]}"
        status = TaskRunStatus.AWAITING_APPROVAL if requires_approval else TaskRunStatus.PENDING
        rec = BackgroundTaskRecord(
            task_id=task_id,
            tenant_id=t,
            agent_id=a,
            task_def_id=task_def_id,
            idempotency_key=idem,
            status=status,
            requires_approval=requires_approval,
            approved=not requires_approval,
        )
        self._tasks[(t, task_id)] = rec
        self._idempotency_index[(t, idem)] = task_id
        return rec

    def approve_task(self, *, tenant_id: str, task_id: str) -> BackgroundTaskRecord:
        rec = self._tasks.get((tenant_id, task_id))
        if rec is None:
            raise KeyError(f"Task '{task_id}' not found for tenant '{tenant_id}'.")
        if rec.status == TaskRunStatus.UNKNOWN:
            raise RuntimeError("Cannot approve or re-dispatch task in UNKNOWN state.")
        rec.approved = True
        if rec.status == TaskRunStatus.AWAITING_APPROVAL:
            rec.status = TaskRunStatus.PENDING
        rec.updated_at = time.time()
        return rec

    def run_task(
        self,
        *,
        tenant_id: str,
        task_id: str,
        runner: Callable[[BackgroundTaskRecord], Dict[str, Any]],
    ) -> BackgroundTaskRecord:
        rec = self._tasks.get((tenant_id, task_id))
        if rec is None:
            raise KeyError(f"Task '{task_id}' not found for tenant '{tenant_id}'.")
        if rec.status == TaskRunStatus.UNKNOWN:
            raise RuntimeError(f"Task '{task_id}' is in UNKNOWN state; manual reconciliation required.")
        if rec.requires_approval and not rec.approved:
            rec.status = TaskRunStatus.AWAITING_APPROVAL
            rec.updated_at = time.time()
            raise PermissionError(f"Task '{task_id}' requires human approval before execution.")
        if rec.status in (TaskRunStatus.COMPLETED, TaskRunStatus.CANCELLED):
            return rec

        rec.status = TaskRunStatus.RUNNING
        rec.updated_at = time.time()
        fencing_nonce: Optional[str] = None
        if self._has_durable_repo():
            fencing_nonce = self._model_repo.start_tool_execution_fenced(tenant_id, rec.task_id)
        try:
            rec.result = runner(rec)
            if self._has_durable_repo():
                self._model_repo.commit_tool_execution(
                    tenant_id,
                    rec.task_id,
                    rec.result or {},
                    expected_nonce=fencing_nonce,
                )
            rec.status = TaskRunStatus.COMPLETED
        except TimeoutError as exc:
            rec.status = TaskRunStatus.UNKNOWN
            rec.error = f"timeout_unknown:{exc}"
            if self._has_durable_repo() and hasattr(self._model_repo, "fail_tool_execution"):
                self._model_repo.fail_tool_execution(
                    tenant_id,
                    rec.task_id,
                    rec.error,
                    is_ambiguous=True,
                    expected_nonce=fencing_nonce,
                )
        except Exception as exc:
            rec.status = TaskRunStatus.FAILED
            rec.error = str(exc)
            if self._has_durable_repo() and hasattr(self._model_repo, "fail_tool_execution"):
                self._model_repo.fail_tool_execution(
                    tenant_id,
                    rec.task_id,
                    rec.error,
                    is_ambiguous=False,
                    expected_nonce=fencing_nonce,
                )
        rec.updated_at = time.time()
        return rec

    def cancel_task(self, *, tenant_id: str, task_id: str) -> BackgroundTaskRecord:
        with self._lock:
            rec = self._tasks.get((tenant_id, task_id))
            if rec is None:
                raise KeyError(f"Task '{task_id}' not found for tenant '{tenant_id}'.")
            if rec.status in (TaskRunStatus.COMPLETED, TaskRunStatus.FAILED):
                return rec
            rec.status = TaskRunStatus.CANCELLED
            rec.updated_at = time.time()
            return rec

    def shutdown(self) -> int:
        """Cancels all non-terminal background tasks on scheduler shutdown."""
        with self._lock:
            self._shutting_down = True
            cancelled = 0
            for rec in self._tasks.values():
                if rec.status in (
                    TaskRunStatus.PENDING,
                    TaskRunStatus.AWAITING_APPROVAL,
                    TaskRunStatus.RUNNING,
                ):
                    rec.status = TaskRunStatus.CANCELLED
                    rec.error = "scheduler_shutdown"
                    rec.updated_at = time.time()
                    cancelled += 1
            return cancelled

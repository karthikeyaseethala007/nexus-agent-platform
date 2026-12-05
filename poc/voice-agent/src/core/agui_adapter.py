"""
Optional AG-UI Interoperability Adapter, Pluggable Isolated Computer Execution,
and Unified Agent Workspace Snapshot (Phase 3: Selective OpenBot Integration).

Provides an optional, zero-CopilotKit-Intelligence-dependency AG-UI event adapter
that translates Nexus text-agent turns, tool calls, and delegation state into
standard AG-UI frames while preserving Nexus's FastAPI control plane and
PostgreSQL authorization.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple

from .agent_workspace import AgentMemoryStore, AgentTaskScheduler, AgentWorkspace


@dataclass(frozen=True)
class AGUIEvent:
    """Standardized AG-UI-compatible event envelope."""

    type: str
    run_id: str
    thread_id: str
    tenant_id: str
    agent_id: str
    seq: int = 0
    event_id: str = ""
    timestamp: float = field(default_factory=time.time)
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_sse(self) -> str:
        eid = self.event_id or f"{self.run_id}:{self.seq}"
        body = {
            "eventId": eid,
            "seq": self.seq,
            "type": self.type,
            "runId": self.run_id,
            "threadId": self.thread_id,
            "tenantId": self.tenant_id,
            "agentId": self.agent_id,
            "timestamp": self.timestamp,
            **self.payload,
        }
        return f"id: {eid}\nevent: {self.type}\ndata: {json.dumps(body, default=str)}\n\n"


class AGUIEventAdapter:
    """
    Optional AG-UI event translator over Nexus text-agent turn outcomes.
    Does not replace Nexus's text-agent execution pipeline or require external runtimes.
    """

    @staticmethod
    def from_text_turn_result(
        *,
        tenant_id: str,
        agent_id: str,
        session_id: str,
        run_id: Optional[str] = None,
        turn_result: Dict[str, Any],
        last_event_id: Optional[str] = None,
    ) -> List[AGUIEvent]:
        rid = run_id or f"run_{uuid.uuid4().hex[:12]}"
        raw_events: List[AGUIEvent] = [
            AGUIEvent(
                type="RUN_STARTED",
                run_id=rid,
                thread_id=session_id,
                tenant_id=tenant_id,
                agent_id=agent_id,
            )
        ]

        tool_results = turn_result.get("tool_results") or []
        for idx, tr in enumerate(tool_results):
            call_id = str(tr.get("tool_execution_id") or tr.get("call_id") or f"tc_{idx}")
            tool_name = str(tr.get("tool_name") or tr.get("name") or "unknown_tool")
            raw_events.append(
                AGUIEvent(
                    type="TOOL_CALL_START",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    payload={"toolCallId": call_id, "toolCallName": tool_name},
                )
            )
            raw_events.append(
                AGUIEvent(
                    type="TOOL_CALL_RESULT",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    payload={
                        "toolCallId": call_id,
                        "status": str(tr.get("status") or "COMPLETED"),
                        "result": tr.get("result"),
                    },
                )
            )

        assistant_text = str(turn_result.get("response") or turn_result.get("reply") or "")
        if assistant_text:
            msg_id = f"msg_{uuid.uuid4().hex[:10]}"
            raw_events.append(
                AGUIEvent(
                    type="TEXT_MESSAGE_START",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    payload={"messageId": msg_id, "role": "assistant"},
                )
            )
            raw_events.append(
                AGUIEvent(
                    type="TEXT_MESSAGE_CONTENT",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    payload={"messageId": msg_id, "delta": assistant_text},
                )
            )
            raw_events.append(
                AGUIEvent(
                    type="TEXT_MESSAGE_END",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    payload={"messageId": msg_id},
                )
            )

        status = str(turn_result.get("status") or "COMPLETED").upper()
        if status == "FAILED":
            raw_events.append(
                AGUIEvent(
                    type="RUN_ERROR",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    payload={"message": str(turn_result.get("error") or "Text turn failed")},
                )
            )
        else:
            raw_events.append(
                AGUIEvent(
                    type="STATE_SNAPSHOT",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    payload={
                        "snapshot": {
                            "status": status,
                            "pending_approvals": turn_result.get("pending_approvals") or [],
                            "batch_id": turn_result.get("batch_id"),
                        }
                    },
                )
            )
            raw_events.append(
                AGUIEvent(
                    type="RUN_FINISHED",
                    run_id=rid,
                    thread_id=session_id,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                )
            )

        numbered = [
            AGUIEvent(
                type=e.type,
                run_id=e.run_id,
                thread_id=e.thread_id,
                tenant_id=e.tenant_id,
                agent_id=e.agent_id,
                seq=i,
                event_id=f"{rid}:{i}",
                timestamp=e.timestamp,
                payload=e.payload,
            )
            for i, e in enumerate(raw_events)
        ]

        if last_event_id and ":" in last_event_id:
            try:
                prefix, seq_str = last_event_id.rsplit(":", 1)
                if prefix == rid:
                    after_seq = int(seq_str)
                    return [e for e in numbered if e.seq > after_seq]
            except ValueError:
                pass
        return numbered


@dataclass(frozen=True)
class IsolatedExecutionResult:
    status: str  # COMPLETED | DENIED | AWAITING_APPROVAL | TIMEOUT | FAILED
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0
    requires_approval: bool = False
    reason: str = ""


class IsolatedExecutionBackend(Protocol):
    """Pluggable backend protocol for isolated computer/browser execution."""

    async def execute(
        self,
        *,
        command: Sequence[str],
        cwd: str,
        timeout_seconds: float,
    ) -> IsolatedExecutionResult:
        ...


class ApprovalGatedComputerExecutor:
    """
    Controlled, workspace-contained computer/browser execution coordinator.

    - Enforces command allowlists (no arbitrary shell injection).
    - Enforces AgentWorkspace containment.
    - Requires explicit human approval (`approved=True`) for non-read-only commands.
    """

    DEFAULT_SAFE_READ_COMMANDS = frozenset({"ls", "cat", "head", "tail", "wc", "pwd", "stat"})
    SANDBOX_CLASSIFICATION = "APPLICATION_LEVEL_GUARDED_EXECUTOR"

    def isolation_boundary_info(self) -> Dict[str, Any]:
        """Explicitly classifies the executor's security boundary (not an OS kernel sandbox)."""
        return {
            "classification": self.SANDBOX_CLASSIFICATION,
            "os_kernel_sandbox": False,
            "enforced_controls": [
                "canonical_workspace_path_containment",
                "command_allowlist",
                "human_approval_gate_for_mutations",
                "execution_timeout",
            ],
            "unisolated_unless_backend_sandboxes": [
                "network_egress",
                "process_namespace",
                "cpu_and_memory_cgroups",
            ],
        }

    def __init__(
        self,
        *,
        workspace: AgentWorkspace,
        backend: Optional[IsolatedExecutionBackend] = None,
        allowed_commands: Optional[Sequence[str]] = None,
        read_only_commands: Optional[Sequence[str]] = None,
        default_timeout_seconds: float = 15.0,
    ) -> None:
        self.workspace = workspace
        self.backend = backend
        self.read_only_commands = frozenset(read_only_commands or self.DEFAULT_SAFE_READ_COMMANDS)
        self.allowed_commands = frozenset(allowed_commands or self.DEFAULT_SAFE_READ_COMMANDS)
        self.default_timeout_seconds = max(0.5, float(default_timeout_seconds))

    async def run_command(
        self,
        command: Sequence[str] | str,
        *,
        relative_cwd: str = ".",
        approved: bool = False,
        timeout_seconds: Optional[float] = None,
    ) -> IsolatedExecutionResult:
        args = shlex.split(command) if isinstance(command, str) else [str(a) for a in command]
        if not args:
            return IsolatedExecutionResult(
                status="DENIED",
                exit_code=None,
                reason="Empty command is not permitted.",
            )

        exe = args[0].strip()
        if exe not in self.allowed_commands:
            return IsolatedExecutionResult(
                status="DENIED",
                exit_code=None,
                reason=f"Command '{exe}' is not in the agent's approved allowlist.",
            )

        is_read_only = exe in self.read_only_commands
        if not is_read_only and not approved:
            return IsolatedExecutionResult(
                status="AWAITING_APPROVAL",
                exit_code=None,
                requires_approval=True,
                reason=f"Command '{exe}' requires explicit human approval.",
            )

        try:
            safe_cwd = self.workspace.resolve_safe_path(
                "read" if is_read_only else "execute",
                relative_cwd,
                approved=approved or is_read_only,
            )
        except PermissionError as exc:
            return IsolatedExecutionResult(
                status="DENIED",
                exit_code=None,
                reason=str(exc),
            )

        if self.backend is None:
            return IsolatedExecutionResult(
                status="DENIED",
                exit_code=None,
                reason="No isolated execution backend configured.",
            )

        timeout = float(timeout_seconds or self.default_timeout_seconds)
        try:
            return await asyncio.wait_for(
                self.backend.execute(
                    command=args,
                    cwd=str(safe_cwd),
                    timeout_seconds=timeout,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            return IsolatedExecutionResult(
                status="TIMEOUT",
                exit_code=None,
                reason=f"Isolated execution timed out after {timeout}s.",
            )


def build_agent_workspace_snapshot(
    *,
    tenant_id: str,
    agent_id: str,
    agent_record: Optional[Dict[str, Any]] = None,
    memory_store: Optional[AgentMemoryStore] = None,
    scheduler: Optional[AgentTaskScheduler] = None,
    pending_approvals: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Produces a unified, tenant-scoped workspace & activity snapshot for UI/ops views.
    """
    t = (tenant_id or "").strip()
    a = (agent_id or "").strip()
    if not t or not a:
        raise ValueError("tenant_id and agent_id are required.")

    memory_entries = (
        [
            {"namespace": e.namespace, "key": e.key, "updated_at": e.updated_at}
            for e in memory_store.list_entries(tenant_id=t, agent_id=a)
        ]
        if memory_store is not None
        else []
    )
    schedules = (
        [
            {
                "task_def_id": s.task_def_id,
                "name": s.name,
                "enabled": s.enabled,
                "requires_approval": s.requires_approval,
                "max_cost_usd": s.max_cost_usd,
            }
            for s in scheduler.list_schedules(t, agent_id=a)
        ]
        if scheduler is not None
        else []
    )

    return {
        "tenant_id": t,
        "agent_id": a,
        "agent_name": (agent_record or {}).get("name", a),
        "enabled": bool((agent_record or {}).get("enabled", False)),
        "mcp_servers": list((agent_record or {}).get("mcp_servers") or ()),
        "memory_count": len(memory_entries),
        "memory_keys": memory_entries,
        "schedules": schedules,
        "pending_approvals": list(pending_approvals or []),
        "generated_at": time.time(),
    }

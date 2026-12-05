"""
Core Text-Agent Orchestrator (Stage 3C.1 / Hardened Stage 3C.2).

Provides tenant-isolated, agent-scoped multi-turn text execution using:
- Per-session concurrency serialization (prevents interleaved turn corruption)
- resolve_authorized_agent_config(..., require_voice_certified=False) at every boundary
- Persistent conversation history & events via PostgresModelRepository
- ModelManager + OpenRouterAdapter (is_voice=False, no mock fallback in strict mode)
- Authorized MCP tool discovery/execution & n8n workflow dispatch with human approval
- Durable usage accounting & UNKNOWN timeout preservation
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from src.core.agent_config import AgentConfigurationError, AuthorizedAgentConfig, resolve_authorized_agent_config
from src.core.model_manager import (
    AmbiguousToolExecutionError,
    ChatRequest,
    ConcurrentToolExecutionError,
    ConflictingToolExecutionError,
    ModelManagerError,
    ProviderTimeoutError,
    ToolCall,
    ToolDefinition,
)
from src.core.observability import GLOBAL_METRICS, scrub_sensitive_string
from src.core.security import VoiceSecurityValidator

logger = logging.getLogger("nexus.text_agent")

_SESSION_LOCKS_GUARD = asyncio.Lock()
_SESSION_LOCKS: Dict[Tuple[str, str], asyncio.Lock] = {}
_SESSION_LOCK_REFCOUNTS: Dict[Tuple[str, str], int] = {}


class _SessionTurnLock:
    """Async context manager serializing turns per (tenant_id, session_id) with bounded cleanup."""

    def __init__(self, tenant_id: str, session_id: str) -> None:
        self._key = (tenant_id, session_id)
        self._lock: Optional[asyncio.Lock] = None

    async def __aenter__(self) -> "_SessionTurnLock":
        async with _SESSION_LOCKS_GUARD:
            lock = _SESSION_LOCKS.get(self._key)
            if lock is None:
                lock = asyncio.Lock()
                _SESSION_LOCKS[self._key] = lock
            _SESSION_LOCK_REFCOUNTS[self._key] = _SESSION_LOCK_REFCOUNTS.get(self._key, 0) + 1
            self._lock = lock
        await self._lock.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            if self._lock is not None and self._lock.locked():
                self._lock.release()
        finally:
            async with _SESSION_LOCKS_GUARD:
                remaining = _SESSION_LOCK_REFCOUNTS.get(self._key, 1) - 1
                if remaining <= 0:
                    _SESSION_LOCK_REFCOUNTS.pop(self._key, None)
                    _SESSION_LOCKS.pop(self._key, None)
                else:
                    _SESSION_LOCK_REFCOUNTS[self._key] = remaining


class TextAgentError(RuntimeError):
    """Base error for text-agent orchestration with structured HTTP mapping metadata."""

    def __init__(self, error_code: str, message: str, *, status_code: int = 500) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = scrub_sensitive_string(message)
        self.status_code = status_code


def _build_n8n_tool_definitions(agent_config: AuthorizedAgentConfig) -> List[ToolDefinition]:
    """Builds ToolDefinitions for enabled, authorized n8n workflows on the agent."""
    defs: List[ToolDefinition] = []
    policies = agent_config.n8n_workflow_policies or {}
    seen = set()

    if policies:
        for wf_id, pol in policies.items():
            if not getattr(pol, "enabled", True):
                continue
            if agent_config.n8n_workflows and wf_id not in agent_config.n8n_workflows:
                continue
            seen.add(wf_id)
            defs.append(
                ToolDefinition(
                    name=f"n8n:{wf_id}",
                    description=f"Execute authorized n8n workflow '{wf_id}' (risk={pol.risk_level}).",
                    parameters={"type": "object", "properties": {}, "additionalProperties": True},
                )
            )
    else:
        for wf_id in agent_config.n8n_workflows or ():
            if wf_id in seen:
                continue
            seen.add(wf_id)
            defs.append(
                ToolDefinition(
                    name=f"n8n:{wf_id}",
                    description=f"Execute authorized n8n workflow '{wf_id}'.",
                    parameters={"type": "object", "properties": {}, "additionalProperties": True},
                )
            )
    return defs


def _history_turns_to_messages(
    turns: List[Dict[str, Any]],
    *,
    system_prompt: str,
) -> List[Dict[str, Any]]:
    """Reconstructs model chat messages from persisted voice_session_turns rows in deterministic order."""
    ordered = sorted(turns, key=lambda t: (int(t.get("seq_no") or 0), int(t.get("turn_id") or 0)))
    messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for turn in ordered:
        role = str(turn.get("role") or "").strip().lower()
        content = str(turn.get("content") or "")
        if role in ("user", "assistant"):
            messages.append({"role": role, "content": content})
        elif role == "tool":
            tool_exec_id = turn.get("tool_execution_id")
            tool_res = turn.get("tool_result")
            serialized = json.dumps(tool_res, default=str) if tool_res is not None else content
            msg: Dict[str, Any] = {"role": "tool", "content": serialized}
            if tool_exec_id:
                msg["tool_call_id"] = str(tool_exec_id)
            messages.append(msg)
    return messages


def _format_assistant_tool_calls(tool_calls: List[ToolCall]) -> List[Dict[str, Any]]:
    return [
        {
            "id": tc.id,
            "type": "function",
            "function": {
                "name": tc.name,
                "arguments": json.dumps(tc.arguments if isinstance(tc.arguments, dict) else {}),
            },
        }
        for tc in tool_calls
    ]


def _verify_session_and_agent(
    *,
    tenant_id: str,
    session_id: str,
    model_repo: Any,
    model_manager: Any,
    strict_mode: bool,
) -> Tuple[Dict[str, Any], AuthorizedAgentConfig]:
    """Verifies active session ownership and authorized, enabled, non-revoked agent config."""
    try:
        ownership = model_repo.get_agent_session_ownership(session_id=session_id, tenant_id=tenant_id)
    except Exception as exc:
        raise TextAgentError(
            "ERR_MEMORY_UNAVAILABLE",
            f"Failed to verify session ownership: {type(exc).__name__}",
            status_code=503,
        ) from exc

    if ownership is None:
        raise TextAgentError("ERR_SESSION_NOT_FOUND", "Text session not found for tenant.", status_code=404)

    if str(ownership.get("lifecycle_state") or "") not in ("RESERVED", "ACTIVE"):
        raise TextAgentError(
            "ERR_SESSION_ENDED",
            f"Session '{session_id}' is in state '{ownership.get('lifecycle_state')}' and cannot accept messages.",
            status_code=409,
        )

    agent_id = str(ownership.get("agent_id") or "").strip()
    try:
        agent_config = resolve_authorized_agent_config(
            tenant_id=tenant_id,
            agent_id=agent_id,
            model_repo=model_repo,
            model_manager=model_manager,
            strict_mode=strict_mode,
            require_voice_certified=False,
        )
    except AgentConfigurationError as exc:
        raise TextAgentError("ERR_AGENT_UNAUTHORIZED", str(exc), status_code=403) from exc

    return ownership, agent_config


def _turn_execution_prefix(tenant_id: str, session_id: str, turn_key: str) -> str:
    """Derives a deterministic, tenant- and session-scoped execution ID prefix for a turn."""
    digest = hashlib.sha256(f"{tenant_id}|{session_id}|{turn_key}".encode("utf-8")).hexdigest()[:20]
    return f"txt:{digest}:"


def _reconstruct_deduplicated_reply(
    *,
    hist: Dict[str, Any],
    user_turn_rec: Dict[str, Any],
    turn_key: str,
    session_id: str,
    tenant_id: str,
    agent_config: AuthorizedAgentConfig,
    t_start: float,
    db_ms: float,
) -> Optional[Dict[str, Any]]:
    """Reconstructs the original normalized response for an idempotent duplicate turn."""
    prior_turns = sorted(
        hist.get("turns") or [],
        key=lambda t: (int(t.get("seq_no") or 0), int(t.get("turn_id") or 0)),
    )
    user_seq = int(user_turn_rec.get("seq_no") or 0)

    turn_tool_results: List[Dict[str, Any]] = []
    pending_approvals: List[Dict[str, Any]] = []
    assistant_turn: Optional[Dict[str, Any]] = None

    for pt in prior_turns:
        seq = int(pt.get("seq_no") or 0)
        if seq <= user_seq:
            continue
        role = pt.get("role")
        if role == "user":
            break
        if role == "tool" and isinstance(pt.get("tool_result"), dict):
            tr = pt["tool_result"]
            turn_tool_results.append(tr)
            if tr.get("status") == "PENDING_APPROVAL":
                pending_approvals.append(tr)
        elif role == "assistant":
            assistant_turn = pt
            break

    has_unknown = any(
        str(tr.get("status") or "").upper() == "UNKNOWN" or bool(tr.get("reconciliation_required"))
        for tr in turn_tool_results
    )

    if assistant_turn is None:
        if has_unknown:
            return {
                "status": "UNKNOWN_RECONCILIATION_REQUIRED",
                "deduplicated": True,
                "session_id": session_id,
                "tenant_id": tenant_id,
                "agent_id": agent_config.agent_id,
                "model_id": agent_config.model_id,
                "reply": "Tool execution outcome is UNKNOWN; reconciliation required before retrying.",
                "user_turn_id": user_turn_rec.get("turn_id"),
                "assistant_turn_id": None,
                "tool_results": turn_tool_results,
                "pending_approvals": pending_approvals,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                "timings_ms": {
                    "total_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
                    "model_ms": 0.0,
                    "db_ms": round(db_ms, 3),
                    "tool_ms": 0.0,
                },
            }
        if pending_approvals:
            return {
                "status": "WAITING_HUMAN_APPROVAL",
                "deduplicated": True,
                "session_id": session_id,
                "tenant_id": tenant_id,
                "agent_id": agent_config.agent_id,
                "model_id": agent_config.model_id,
                "reply": "Action requires human approval before execution.",
                "user_turn_id": user_turn_rec.get("turn_id"),
                "assistant_turn_id": None,
                "tool_results": turn_tool_results,
                "pending_approvals": pending_approvals,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                "timings_ms": {
                    "total_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
                    "model_ms": 0.0,
                    "db_ms": round(db_ms, 3),
                    "tool_ms": 0.0,
                },
            }
        return None

    status = "WAITING_HUMAN_APPROVAL" if pending_approvals else "COMPLETED"
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}
    for evt in hist.get("events") or []:
        if evt.get("event_type") == "text_turn_completed" and isinstance(evt.get("payload"), dict):
            p = evt["payload"]
            if p.get("turn_key") == turn_key:
                status = str(p.get("status") or status)
                if isinstance(p.get("usage"), dict):
                    usage = dict(p["usage"])
                break

    return {
        "status": status,
        "deduplicated": True,
        "session_id": session_id,
        "tenant_id": tenant_id,
        "agent_id": agent_config.agent_id,
        "model_id": agent_config.model_id,
        "reply": assistant_turn.get("content") or "",
        "user_turn_id": user_turn_rec.get("turn_id"),
        "assistant_turn_id": assistant_turn.get("turn_id"),
        "tool_results": turn_tool_results,
        "pending_approvals": pending_approvals,
        "usage": usage,
        "timings_ms": {
            "total_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
            "model_ms": 0.0,
            "db_ms": round(db_ms, 3),
            "tool_ms": 0.0,
        },
    }


async def execute_text_agent_turn(
    *,
    tenant_id: str,
    session_id: str,
    user_message: str,
    actor_id: str,
    raw_token: Optional[str],
    model_repo: Any,
    model_manager: Any,
    mcp_bridge: Optional[Any] = None,
    n8n_bridge: Optional[Any] = None,
    strict_mode: bool = False,
    idempotency_key: Optional[str] = None,
    max_tool_rounds: int = 5,
    turn_timeout_sec: Optional[float] = 120.0,
) -> Dict[str, Any]:
    """
    Executes one authenticated, tenant-scoped text-agent turn with per-session
    serialization, bounded execution lifetime, cancellation-safe PostgreSQL advisory
    lock cleanup, persistent multi-turn memory, and low-cardinality operational metrics.
    """
    t_start = time.perf_counter()

    if model_repo is None or not hasattr(model_repo, "get_voice_session_history"):
        raise TextAgentError("ERR_REPO_UNCONFIGURED", "Persistent session repository is required.", status_code=503)
    if model_manager is None:
        raise TextAgentError("ERR_MODEL_MANAGER_UNCONFIGURED", "ModelManager is not configured.", status_code=503)
    if turn_timeout_sec is not None and float(turn_timeout_sec) <= 0:
        raise TextAgentError("ERR_INVALID_TIMEOUT", "turn_timeout_sec must be strictly positive.", status_code=400)

    clean_msg = (user_message or "").strip()
    if not clean_msg:
        raise TextAgentError("ERR_INVALID_MESSAGE", "Message content must be non-empty.", status_code=400)

    t_lock_start = time.perf_counter()
    outcome_label = "error"
    try:
        async with _SessionTurnLock(tenant_id, session_id):
            pg_lock_conn = None
            if hasattr(model_repo, "acquire_session_turn_lock"):
                cancel_event = threading.Event()
                conn_holder: Dict[str, Any] = {}
                sig = inspect.signature(model_repo.acquire_session_turn_lock)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                lock_kwargs: Dict[str, Any] = {"tenant_id": tenant_id, "session_id": session_id}
                if has_varkw or "cancel_event" in sig.parameters:
                    lock_kwargs["cancel_event"] = cancel_event
                if has_varkw or "conn_holder" in sig.parameters:
                    lock_kwargs["conn_holder"] = conn_holder
                lock_task = asyncio.create_task(
                    asyncio.to_thread(model_repo.acquire_session_turn_lock, **lock_kwargs)
                )
                try:
                    if turn_timeout_sec is not None:
                        pg_lock_conn = await asyncio.wait_for(
                            asyncio.shield(lock_task),
                            timeout=float(turn_timeout_sec),
                        )
                    else:
                        pg_lock_conn = await asyncio.shield(lock_task)
                except (asyncio.CancelledError, asyncio.TimeoutError) as exc:
                    cancel_event.set()
                    held = conn_holder.get("conn")
                    if held is not None and hasattr(held, "cancel"):
                        try:
                            held.cancel()
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(asyncio.shield(lock_task), timeout=0.5)
                    except Exception:
                        pass
                    if isinstance(exc, asyncio.TimeoutError):
                        outcome_label = "timeout"
                        raise TextAgentError(
                            "ERR_TURN_TIMEOUT_AMBIGUOUS",
                            "Timed out waiting for session turn lock.",
                            status_code=504,
                        ) from exc
                    outcome_label = "cancelled"
                    raise
                except Exception as exc:
                    raise TextAgentError(
                        "ERR_MEMORY_UNAVAILABLE",
                        f"Failed to acquire cross-process session lock: {type(exc).__name__}",
                        status_code=503,
                    ) from exc

            GLOBAL_METRICS.text_lock_wait_duration_seconds.observe(max(0.0, time.perf_counter() - t_lock_start))
            try:
                coro = _execute_text_agent_turn_locked(
                    t_start=t_start,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    clean_msg=clean_msg,
                    actor_id=actor_id,
                    raw_token=raw_token,
                    model_repo=model_repo,
                    model_manager=model_manager,
                    mcp_bridge=mcp_bridge,
                    n8n_bridge=n8n_bridge,
                    strict_mode=strict_mode,
                    idempotency_key=idempotency_key,
                    max_tool_rounds=max_tool_rounds,
                )
                if turn_timeout_sec is not None:
                    result = await asyncio.wait_for(coro, timeout=float(turn_timeout_sec))
                else:
                    result = await coro

                st = str(result.get("status") or "COMPLETED").lower()
                outcome_label = st
                timings = result.get("timings_ms") or {}
                GLOBAL_METRICS.text_model_duration_seconds.observe(float(timings.get("model_ms", 0.0)) / 1000.0)
                GLOBAL_METRICS.text_tool_duration_seconds.observe(float(timings.get("tool_ms", 0.0)) / 1000.0)
                return result
            except asyncio.TimeoutError as exc:
                outcome_label = "timeout"
                raise TextAgentError(
                    "ERR_TURN_TIMEOUT_AMBIGUOUS",
                    "Text-agent turn exceeded maximum execution lifetime; outcome ambiguous.",
                    status_code=504,
                ) from exc
            except asyncio.CancelledError:
                outcome_label = "cancelled"
                raise
            except TextAgentError as exc:
                if exc.status_code == 504:
                    outcome_label = "timeout"
                raise
            finally:
                if pg_lock_conn is not None and hasattr(model_repo, "release_session_turn_lock"):
                    release_task = asyncio.create_task(
                        asyncio.to_thread(
                            model_repo.release_session_turn_lock,
                            pg_lock_conn,
                            tenant_id=tenant_id,
                            session_id=session_id,
                        )
                    )
                    re_raise_cancel = False
                    while not release_task.done():
                        try:
                            await asyncio.shield(release_task)
                        except asyncio.CancelledError:
                            re_raise_cancel = True
                        except Exception as cleanup_exc:
                            GLOBAL_METRICS.text_cleanup_failures_total.inc(
                                error_type=type(cleanup_exc).__name__
                            )
                            logger.error(
                                "Text-agent session lock release failed: %s",
                                scrub_sensitive_string(str(cleanup_exc)),
                            )
                            break
                    if re_raise_cancel:
                        raise asyncio.CancelledError()
    except asyncio.CancelledError:
        outcome_label = "cancelled"
        raise
    finally:
        GLOBAL_METRICS.text_turns_total.inc(outcome=outcome_label)
        GLOBAL_METRICS.text_turn_duration_seconds.observe(max(0.0, time.perf_counter() - t_start))


async def _execute_text_agent_turn_locked(
    *,
    t_start: float,
    tenant_id: str,
    session_id: str,
    clean_msg: str,
    actor_id: str,
    raw_token: Optional[str],
    model_repo: Any,
    model_manager: Any,
    mcp_bridge: Optional[Any],
    n8n_bridge: Optional[Any],
    strict_mode: bool,
    idempotency_key: Optional[str],
    max_tool_rounds: int,
) -> Dict[str, Any]:
    if True:
        # 1. Load persistent session ownership & history (fail explicitly on DB errors)
        t_db_start = time.perf_counter()
        try:
            hist = model_repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
        except Exception as exc:
            raise TextAgentError(
                "ERR_MEMORY_UNAVAILABLE",
                f"Failed to load persistent conversation history: {type(exc).__name__}",
                status_code=503,
            ) from exc
        db_ms = (time.perf_counter() - t_db_start) * 1000.0

        if hist is None:
            raise TextAgentError("ERR_SESSION_NOT_FOUND", "Text session not found for tenant.", status_code=404)

        ownership = hist["session"]
        if str(ownership.get("lifecycle_state") or "") not in ("RESERVED", "ACTIVE"):
            raise TextAgentError(
                "ERR_SESSION_ENDED",
                f"Session '{session_id}' is in state '{ownership.get('lifecycle_state')}' and cannot accept messages.",
                status_code=409,
            )

        agent_id = str(ownership.get("agent_id") or "").strip()

        # 2. Resolve authoritative tenant-scoped agent configuration (enforces enabled/not revoked)
        try:
            agent_config = resolve_authorized_agent_config(
                tenant_id=tenant_id,
                agent_id=agent_id,
                model_repo=model_repo,
                model_manager=model_manager,
                strict_mode=strict_mode,
                require_voice_certified=False,
            )
        except AgentConfigurationError as exc:
            raise TextAgentError("ERR_AGENT_UNAUTHORIZED", str(exc), status_code=403) from exc

        # 3. Redact PII before persistence & model dispatch
        user_redacted, _ = VoiceSecurityValidator.redact_pii(clean_msg)
        turn_key = (idempotency_key or "").strip() or f"text-turn-{uuid.uuid4().hex[:16]}"
        turn_prefix = _turn_execution_prefix(tenant_id, session_id, turn_key)

        t_persist_start = time.perf_counter()
        try:
            user_turn_rec = model_repo.append_voice_turn(
                tenant_id=tenant_id,
                agent_id=agent_config.agent_id,
                session_id=session_id,
                idempotency_key=f"{turn_key}:user",
                role="user",
                content=user_redacted,
            )
        except Exception as exc:
            raise TextAgentError(
                "ERR_MEMORY_PERSISTENCE_FAILED",
                f"Failed to persist user turn: {type(exc).__name__}",
                status_code=503,
            ) from exc
        db_ms += (time.perf_counter() - t_persist_start) * 1000.0

        recovered_tool_results: List[Dict[str, Any]] = []
        start_round = 0
        if user_turn_rec.get("deduplicated"):
            cached = _reconstruct_deduplicated_reply(
                hist=hist,
                user_turn_rec=user_turn_rec,
                turn_key=turn_key,
                session_id=session_id,
                tenant_id=tenant_id,
                agent_config=agent_config,
                t_start=t_start,
                db_ms=db_ms,
            )
            if cached is not None:
                return cached
            messages = _history_turns_to_messages(hist.get("turns") or [], system_prompt=agent_config.system_prompt)
            if hasattr(model_repo, "find_session_tool_executions"):
                ordered_hist = sorted(
                    hist.get("turns") or [],
                    key=lambda t: (int(t.get("seq_no") or 0), int(t.get("turn_id") or 0)),
                )
                user_seq = int(user_turn_rec.get("seq_no") or 0)
                user_created_at = user_turn_rec.get("created_at")
                has_earlier_turn = any(int(t.get("seq_no") or 0) < user_seq for t in ordered_hist)
                prior_turn_tools: List[Dict[str, Any]] = []
                for t in ordered_hist:
                    if int(t.get("seq_no") or 0) > user_seq:
                        if t.get("role") == "user":
                            break
                        if t.get("role") == "tool" and isinstance(t.get("tool_result"), dict):
                            prior_turn_tools.append(t["tool_result"])

                known_turn_tool_ids = {
                    str(t.get("tool_execution_id"))
                    for t in ordered_hist
                    if t.get("role") == "tool" and t.get("tool_execution_id")
                }
                durable_records: List[Dict[str, Any]] = []
                batch_events = [
                    evt.get("payload")
                    for evt in (hist.get("events") or [])
                    if evt.get("event_type") == "text_tool_intent_batch"
                    and isinstance(evt.get("payload"), dict)
                    and evt["payload"].get("turn_key") == turn_key
                ]
                batch_events.sort(key=lambda p: int(p.get("round_idx") or 0))
                if batch_events and hasattr(model_repo, "get_tool_execution_record"):
                    max_batch_round = -1
                    for b_payload in batch_events:
                        max_batch_round = max(max_batch_round, int(b_payload.get("round_idx") or 0))
                        b_intents = sorted(
                            b_payload.get("intents") or [],
                            key=lambda it: int(it.get("index") or 0),
                        )
                        for item in b_intents:
                            ex_id = str(item.get("tool_execution_id") or "")
                            rec = model_repo.get_tool_execution_record(tenant_id, ex_id)
                            if rec is None:
                                GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="failure")
                                raise TextAgentError(
                                    "ERR_TOOL_RECOVERY_FAILED",
                                    f"Recorded batch intent '{ex_id}' is missing from durable execution store.",
                                    status_code=500,
                                )
                            if (
                                rec.get("tool_name") != item.get("tool_name")
                                or rec.get("arguments_hash") != item.get("arguments_hash")
                            ):
                                GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="conflict")
                                raise TextAgentError(
                                    "ERR_TOOL_CONFLICT",
                                    f"Durable execution '{ex_id}' conflicts with recorded batch intent.",
                                    status_code=409,
                                )
                            durable_records.append(rec)
                    # Batch already contains all intents in order; avoid duplicating prior_turn_tools
                    prior_turn_tools = []
                else:
                    durable_records = [
                        r
                        for r in model_repo.find_session_tool_executions(tenant_id, session_id)
                        if str(r.get("tool_execution_id") or "") not in known_turn_tool_ids
                        and (
                            not has_earlier_turn
                            or user_created_at is None
                            or r.get("created_at") is None
                            or float(r["created_at"]) >= float(user_created_at) - 0.005
                        )
                    ]
                    max_batch_round = -1
                if durable_records:
                    recovered_entries: List[Dict[str, Any]] = []
                    recovered_pending: List[Dict[str, Any]] = []
                    has_unresolved = False
                    has_pending_approval = False
                    has_failed = False
                    has_undispatched = False
                    max_round = -1

                    for rec in durable_records:
                        exec_id = str(rec.get("tool_execution_id") or "")
                        t_name = str(rec.get("tool_name") or "")
                        st = str(rec.get("status") or "").upper()
                        reconcile_req = bool(rec.get("reconciliation_required"))
                        # Parse round index from "...:r<N>:i<M>" if present
                        try:
                            r_part = exec_id.rsplit(":r", 1)[1].split(":", 1)[0]
                            max_round = max(max_round, int(r_part))
                        except Exception:
                            pass

                        if st in ("UNKNOWN", "EXECUTING") or reconcile_req:
                            has_unresolved = True
                            outcome_key = "executing" if st == "EXECUTING" and not reconcile_req else "unknown"
                            GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome=outcome_key)
                            recovered_entries.append(
                                {
                                    "tool_execution_id": exec_id,
                                    "tool_name": t_name,
                                    "status": "UNKNOWN" if st != "EXECUTING" else "EXECUTING",
                                    "reconciliation_required": True,
                                    "message": rec.get("error_details")
                                    or "Tool execution outcome is unresolved; reconciliation required.",
                                }
                            )
                        elif st == "PENDING_APPROVAL":
                            has_pending_approval = True
                            GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="pending_approval")
                            p_entry = {
                                "tool_execution_id": exec_id,
                                "tool_name": t_name,
                                "status": "PENDING_APPROVAL",
                            }
                            recovered_entries.append(p_entry)
                            recovered_pending.append(p_entry)
                        elif st == "FAILED":
                            has_failed = True
                            GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="failed")
                            recovered_entries.append(
                                {
                                    "tool_execution_id": exec_id,
                                    "tool_name": t_name,
                                    "status": "FAILED",
                                    "message": rec.get("error_details") or f"Tool '{t_name}' failed.",
                                }
                            )
                        elif st == "COMMITTED":
                            payload = rec.get("result_payload")
                            if isinstance(payload, str):
                                try:
                                    payload = json.loads(payload)
                                except Exception:
                                    payload = None
                            if not isinstance(payload, dict):
                                GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="failure")
                                logger.warning("Text-agent durable recovery failed: missing or malformed committed payload.")
                                raise TextAgentError(
                                    "ERR_TOOL_RESULT_UNAVAILABLE",
                                    f"Committed tool execution '{exec_id}' is missing valid persisted result payload.",
                                    status_code=500,
                                )
                            GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="committed")
                            c_entry = {
                                "tool_execution_id": exec_id,
                                "tool_name": t_name,
                                "status": "COMMITTED",
                                "result": payload,
                                "deduplicated": True,
                            }
                            recovered_entries.append(c_entry)
                        else:
                            # PENDING / APPROVED (not yet dispatched) -> fail closed without re-invoking model
                            has_undispatched = True
                            GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="pending")
                            recovered_entries.append(
                                {
                                    "tool_execution_id": exec_id,
                                    "tool_name": t_name,
                                    "status": st or "PENDING",
                                    "message": "Tool execution intent exists and requires explicit continuation/recovery.",
                                }
                            )

                    if has_unresolved or has_undispatched:
                        logger.warning(
                            "Text-agent durable recovery halted: unresolved=%s undispatched=%s count=%d",
                            has_unresolved,
                            has_undispatched,
                            len(recovered_entries),
                        )
                        return {
                            "status": "UNKNOWN_RECONCILIATION_REQUIRED",
                            "deduplicated": True,
                            "session_id": session_id,
                            "tenant_id": tenant_id,
                            "agent_id": agent_config.agent_id,
                            "model_id": agent_config.model_id,
                            "reply": "Tool execution outcome is unresolved; reconciliation required before retrying.",
                            "user_turn_id": user_turn_rec.get("turn_id"),
                            "assistant_turn_id": None,
                            "tool_results": recovered_entries,
                            "pending_approvals": recovered_pending,
                            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                            "timings_ms": {
                                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
                                "model_ms": 0.0,
                                "db_ms": round(db_ms, 3),
                                "tool_ms": 0.0,
                            },
                        }
                    if has_pending_approval:
                        return {
                            "status": "WAITING_HUMAN_APPROVAL",
                            "deduplicated": True,
                            "session_id": session_id,
                            "tenant_id": tenant_id,
                            "agent_id": agent_config.agent_id,
                            "model_id": agent_config.model_id,
                            "reply": "Action requires human approval before execution.",
                            "user_turn_id": user_turn_rec.get("turn_id"),
                            "assistant_turn_id": None,
                            "tool_results": recovered_entries,
                            "pending_approvals": recovered_pending,
                            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                            "timings_ms": {
                                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
                                "model_ms": 0.0,
                                "db_ms": round(db_ms, 3),
                                "tool_ms": 0.0,
                            },
                        }
                    if has_failed:
                        return {
                            "status": "FAILED",
                            "deduplicated": True,
                            "session_id": session_id,
                            "tenant_id": tenant_id,
                            "agent_id": agent_config.agent_id,
                            "model_id": agent_config.model_id,
                            "reply": recovered_entries[-1].get("message") or "Tool execution failed.",
                            "user_turn_id": user_turn_rec.get("turn_id"),
                            "assistant_turn_id": None,
                            "tool_results": recovered_entries,
                            "pending_approvals": [],
                            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                            "timings_ms": {
                                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
                                "model_ms": 0.0,
                                "db_ms": round(db_ms, 3),
                                "tool_ms": 0.0,
                            },
                        }

                    # All durable records are COMMITTED with valid payloads: inject into messages and continue
                    recovered_tool_results = list(prior_turn_tools) + recovered_entries
                    for c_entry in recovered_entries:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": c_entry["tool_execution_id"],
                                "content": json.dumps(c_entry, default=str),
                            }
                        )
                    effective_max_round = max(max_round, max_batch_round)
                    if effective_max_round >= 0:
                        start_round = min(effective_max_round + 1, max_tool_rounds)
        else:
            messages = _history_turns_to_messages(hist.get("turns") or [], system_prompt=agent_config.system_prompt)
            messages.append({"role": "user", "content": user_redacted})

        # 4. Discover authorized MCP tools & n8n workflows
        tool_defs: List[ToolDefinition] = []
        if mcp_bridge is not None and agent_config.enabled_tools:
            reg = getattr(mcp_bridge, "registry", None)
            if reg is not None:
                discovered = await reg.discover_tools(
                    tenant_id=tenant_id,
                    allowed_tools=agent_config.enabled_tools,
                    server_ids=agent_config.mcp_servers or None,
                )
                for item in discovered:
                    m = item.get("manifest", item)
                    tool_defs.append(
                        ToolDefinition(
                            name=item["name"],
                            description=m.get("description", ""),
                            parameters=m.get("input_schema", {"type": "object", "properties": {}}),
                        )
                    )
        tool_defs.extend(_build_n8n_tool_definitions(agent_config))

        # 5. Execute model + authorized tool loop
        tool_results: List[Dict[str, Any]] = list(recovered_tool_results)
        pending_approvals: List[Dict[str, Any]] = []
        model_ms = 0.0
        tool_ms = 0.0
        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}
        final_reply = ""
        status = "COMPLETED"

        for round_idx in range(start_round, max_tool_rounds):
            if round_idx > 0:
                # Re-verify session ownership & agent authorization at every execution boundary
                _, agent_config = _verify_session_and_agent(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    model_repo=model_repo,
                    model_manager=model_manager,
                    strict_mode=strict_mode,
                )

            req = ChatRequest(
                messages=messages,
                model_id=agent_config.model_id,
                tenant_id=tenant_id,
                agent_id=agent_config.agent_id,
                credential_mode=agent_config.credential_mode,
                request_id=f"{turn_key}:r{round_idx}",
                tools=tool_defs,
                is_voice=False,
                session_id=session_id,
            )
            t_m = time.perf_counter()
            try:
                response = await model_manager.execute_chat_with_fallback(req)
            except (ProviderTimeoutError, asyncio.TimeoutError, TimeoutError) as exc:
                raise TextAgentError(
                    "ERR_MODEL_TIMEOUT_AMBIGUOUS",
                    scrub_sensitive_string(str(exc)) or "Model provider request timed out; outcome ambiguous.",
                    status_code=504,
                ) from exc
            except ModelManagerError as exc:
                cause = getattr(exc, "__cause__", None)
                if isinstance(cause, (ProviderTimeoutError, asyncio.TimeoutError, TimeoutError)) or "timed out" in str(exc).lower():
                    raise TextAgentError(
                        "ERR_MODEL_TIMEOUT_AMBIGUOUS",
                        scrub_sensitive_string(str(exc)) or "Model provider request timed out; outcome ambiguous.",
                        status_code=504,
                    ) from exc
                raise TextAgentError(
                    "ERR_MODEL_EXECUTION_FAILED",
                    scrub_sensitive_string(str(exc)),
                    status_code=502,
                ) from exc
            except Exception as exc:
                raise TextAgentError(
                    "ERR_MODEL_PROVIDER_ERROR",
                    f"Model execution failed: {type(exc).__name__}",
                    status_code=502,
                ) from exc
            model_ms += (time.perf_counter() - t_m) * 1000.0

            usage = getattr(response, "usage", None)
            usage_missing_or_zero = (
                usage is None
                or getattr(usage, "usage_malformed", False)
                or (
                    int(getattr(usage, "total_tokens", 0) or 0) <= 0
                    and int(getattr(usage, "prompt_tokens", 0) or 0) <= 0
                    and int(getattr(usage, "completion_tokens", 0) or 0) <= 0
                )
            )
            if strict_mode and usage_missing_or_zero:
                raise TextAgentError(
                    "ERR_USAGE_UNAVAILABLE",
                    "Model provider response lacked valid usage metadata; failing closed.",
                    status_code=502,
                )
            if usage is not None:
                total_usage["prompt_tokens"] += int(getattr(usage, "prompt_tokens", 0) or 0)
                total_usage["completion_tokens"] += int(getattr(usage, "completion_tokens", 0) or 0)
                total_usage["total_tokens"] += int(getattr(usage, "total_tokens", 0) or 0)
            total_usage["cost_usd"] += float(getattr(response, "cost_usd", 0.0) or 0.0)

            tool_calls = list(getattr(response, "tool_calls", None) or [])
            if not tool_calls:
                final_reply = response.content or ""
                break

            # Re-verify session & agent authorization before registering batch or dispatching any tools
            _, agent_config = _verify_session_and_agent(
                tenant_id=tenant_id,
                session_id=session_id,
                model_repo=model_repo,
                model_manager=model_manager,
                strict_mode=strict_mode,
            )

            # Atomically persist complete tool-intent batch before dispatching first tool
            if hasattr(model_repo, "register_text_tool_intent_batch"):
                n8n_wf_set = set(getattr(agent_config, "n8n_workflows", ()) or ())
                n8n_pol_map = getattr(agent_config, "n8n_workflow_policies", None) or {}
                batch_intents = []
                for tc in tool_calls:
                    raw_tname = (tc.name or "").strip()
                    is_n8n_tc = raw_tname.startswith("n8n:") or (
                        (raw_tname in n8n_wf_set or raw_tname in n8n_pol_map) and n8n_bridge is not None
                    )
                    canon_tname = raw_tname[4:] if (is_n8n_tc and raw_tname.startswith("n8n:")) else raw_tname
                    batch_intents.append(
                        {
                            "tool_execution_id": tc.id,
                            "tool_call_id": tc.id,
                            "tool_name": canon_tname,
                            "arguments": tc.arguments if isinstance(tc.arguments, dict) else {},
                        }
                    )
                try:
                    batch_reg = model_repo.register_text_tool_intent_batch(
                        tenant_id=tenant_id,
                        agent_id=agent_config.agent_id,
                        session_id=session_id,
                        turn_key=turn_key,
                        round_idx=round_idx,
                        intents=batch_intents,
                    )
                except ConflictingToolExecutionError as exc:
                    GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="conflict")
                    raise TextAgentError(
                        "ERR_TOOL_CONFLICT",
                        scrub_sensitive_string(str(exc)),
                        status_code=409,
                    ) from exc
                auth_intents = (batch_reg.get("payload") or {}).get("intents") or []
                if len(auth_intents) == len(tool_calls):
                    tool_calls = [
                        ToolCall(
                            id=str(auth_intents[idx]["tool_execution_id"]),
                            name=tc.name,
                            arguments=tc.arguments,
                        )
                        for idx, tc in enumerate(tool_calls)
                    ]

            assistant_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": response.content or "",
                "tool_calls": _format_assistant_tool_calls(tool_calls),
            }
            if getattr(response, "reasoning_details", None) is not None:
                assistant_msg["reasoning_details"] = response.reasoning_details
            messages.append(assistant_msg)

            halt_for_approval = False
            halt_for_unknown = False
            for tool_idx, tc in enumerate(tool_calls):
                # Re-verify session & agent authorization immediately before each tool execution
                _, agent_config = _verify_session_and_agent(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    model_repo=model_repo,
                    model_manager=model_manager,
                    strict_mode=strict_mode,
                )

                t_tool = time.perf_counter()
                try:
                    t_res = await model_manager.execute_authorized_tool_call(
                        agent_config=agent_config,
                        session_id=session_id,
                        tool_call=tc,
                        mcp_bridge=mcp_bridge,
                        n8n_bridge=n8n_bridge,
                        requested_by=actor_id,
                        request_token=raw_token,
                        strict_mode=strict_mode,
                    )
                except ConflictingToolExecutionError as exc:
                    GLOBAL_METRICS.text_recovery_outcomes_total.inc(outcome="conflict")
                    raise TextAgentError(
                        "ERR_TOOL_CONFLICT",
                        scrub_sensitive_string(str(exc)),
                        status_code=409,
                    ) from exc
                except (
                    AmbiguousToolExecutionError,
                    ConcurrentToolExecutionError,
                    asyncio.TimeoutError,
                    TimeoutError,
                ) as exc:
                    t_res = {
                        "status": "UNKNOWN",
                        "reconciliation_required": True,
                        "error_code": type(exc).__name__,
                        "message": scrub_sensitive_string(str(exc)),
                    }
                except Exception as exc:
                    t_res = {
                        "status": "ERROR",
                        "error_code": type(exc).__name__,
                        "message": scrub_sensitive_string(str(exc)),
                    }
                tool_ms += (time.perf_counter() - t_tool) * 1000.0

                entry = {
                    "tool_call_id": tc.id,
                    "tool_execution_id": tc.id,
                    "tool_name": tc.name,
                    **t_res,
                }
                tool_results.append(entry)

                t_p = time.perf_counter()
                try:
                    model_repo.append_voice_turn(
                        tenant_id=tenant_id,
                        agent_id=agent_config.agent_id,
                        session_id=session_id,
                        idempotency_key=f"{turn_key}:tool:{round_idx}:{tc.id}",
                        role="tool",
                        content=f"tool:{tc.name}",
                        tool_execution_id=tc.id,
                        tool_result=entry,
                    )
                except Exception as exc:
                    raise TextAgentError(
                        "ERR_MEMORY_PERSISTENCE_FAILED",
                        f"Failed to persist tool turn: {type(exc).__name__}",
                        status_code=503,
                    ) from exc
                db_ms += (time.perf_counter() - t_p) * 1000.0

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(entry, default=str),
                    }
                )
                if t_res.get("status") == "PENDING_APPROVAL":
                    pending_approvals.append(entry)
                    halt_for_approval = True
                elif t_res.get("status") == "UNKNOWN" or t_res.get("reconciliation_required"):
                    halt_for_unknown = True

            if halt_for_approval:
                status = "WAITING_HUMAN_APPROVAL"
                final_reply = response.content or "Action requires human approval before execution."
                break
            if halt_for_unknown:
                status = "UNKNOWN_RECONCILIATION_REQUIRED"
                final_reply = "Tool execution outcome is UNKNOWN; reconciliation required before retrying."
                break
        else:
            status = "MAX_TOOL_ROUNDS_REACHED"
            final_reply = "Tool execution limit reached for this turn."

        # 6. Re-verify session & agent authorization before persisting final assistant reply
        _, agent_config = _verify_session_and_agent(
            tenant_id=tenant_id,
            session_id=session_id,
            model_repo=model_repo,
            model_manager=model_manager,
            strict_mode=strict_mode,
        )

        # 7. Persist assistant reply & turn audit event idempotently
        t_p2 = time.perf_counter()
        try:
            assistant_turn_rec = model_repo.append_voice_turn(
                tenant_id=tenant_id,
                agent_id=agent_config.agent_id,
                session_id=session_id,
                idempotency_key=f"{turn_key}:assistant",
                role="assistant",
                content=final_reply,
            )
            if hasattr(model_repo, "append_voice_event"):
                model_repo.append_voice_event(
                    tenant_id=tenant_id,
                    agent_id=agent_config.agent_id,
                    session_id=session_id,
                    idempotency_key=f"{turn_key}:event",
                    event_type="text_turn_completed",
                    payload={
                        "turn_key": turn_key,
                        "actor_id": actor_id,
                        "status": status,
                        "model_id": agent_config.model_id,
                        "tool_count": len(tool_results),
                        "pending_approval_count": len(pending_approvals),
                        "usage": total_usage,
                    },
                )
        except Exception as exc:
            raise TextAgentError(
                "ERR_MEMORY_PERSISTENCE_FAILED",
                f"Failed to persist assistant turn: {type(exc).__name__}",
                status_code=503,
            ) from exc
        db_ms += (time.perf_counter() - t_p2) * 1000.0

        total_ms = (time.perf_counter() - t_start) * 1000.0
        return {
            "status": status,
            "session_id": session_id,
            "tenant_id": tenant_id,
            "agent_id": agent_config.agent_id,
            "model_id": agent_config.model_id,
            "reply": final_reply,
            "user_turn_id": user_turn_rec.get("turn_id"),
            "assistant_turn_id": assistant_turn_rec.get("turn_id"),
            "tool_results": tool_results,
            "pending_approvals": pending_approvals,
            "usage": total_usage,
            "timings_ms": {
                "total_ms": round(total_ms, 3),
                "model_ms": round(model_ms, 3),
                "db_ms": round(db_ms, 3),
                "tool_ms": round(tool_ms, 3),
            },
        }


async def continue_text_tool_intent_batch(
    *,
    tenant_id: str,
    session_id: str,
    turn_key: str,
    round_idx: int = 0,
    actor_id: str,
    model_repo: Any,
    model_manager: Any,
    mcp_bridge: Optional[Any] = None,
    n8n_bridge: Optional[Any] = None,
    strict_mode: bool = False,
) -> Dict[str, Any]:
    """
    Explicitly continues an existing durable `text_tool_intent_batch` after interruption
    or human approval without generating replacement tool intents, bypassing approval/SoD,
    or re-dispatching COMMITTED/UNKNOWN/EXECUTING operations.
    """
    t_start = time.perf_counter()
    clean_turn = (turn_key or "").strip()
    clean_actor = (actor_id or "").strip()
    if not clean_turn or not clean_actor:
        raise TextAgentError("ERR_INVALID_CONTINUATION", "turn_key and actor_id are required.", status_code=400)
    if model_repo is None or not hasattr(model_repo, "get_voice_session_history"):
        raise TextAgentError("ERR_REPO_UNCONFIGURED", "Persistent session repository is required.", status_code=503)
    if model_manager is None:
        raise TextAgentError("ERR_MODEL_MANAGER_UNCONFIGURED", "ModelManager is not configured.", status_code=503)

    from src.core.model_persistence import (
        ApprovalExpiredError,
        ApprovalReplayError,
        UnauthorizedApproverError,
    )

    async with _SessionTurnLock(tenant_id, session_id):
        pg_lock_conn = None
        if hasattr(model_repo, "acquire_session_turn_lock"):
            pg_lock_conn = await asyncio.to_thread(
                model_repo.acquire_session_turn_lock,
                tenant_id=tenant_id,
                session_id=session_id,
            )
        try:
            hist = model_repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
            if hist is None:
                raise TextAgentError("ERR_SESSION_NOT_FOUND", "Text session not found for tenant.", status_code=404)

            _, agent_config = _verify_session_and_agent(
                tenant_id=tenant_id,
                session_id=session_id,
                model_repo=model_repo,
                model_manager=model_manager,
                strict_mode=strict_mode,
            )

            # Locate authoritative durable batch event (never create a replacement batch)
            batch_payload: Optional[Dict[str, Any]] = None
            for evt in hist.get("events") or []:
                if evt.get("event_type") == "text_tool_intent_batch" and isinstance(evt.get("payload"), dict):
                    p = evt["payload"]
                    if p.get("turn_key") == clean_turn and int(p.get("round_idx", 0)) == int(round_idx):
                        batch_payload = p
                        break
            if batch_payload is None:
                raise TextAgentError(
                    "ERR_BATCH_NOT_FOUND",
                    f"Durable tool-intent batch for turn '{clean_turn}' round {round_idx} not found.",
                    status_code=404,
                )

            # Find originating user turn for idempotent reply reconstruction
            user_turn_rec: Optional[Dict[str, Any]] = None
            for t in hist.get("turns") or []:
                if t.get("role") == "user":
                    user_turn_rec = t
            if user_turn_rec is not None:
                cached = _reconstruct_deduplicated_reply(
                    hist=hist,
                    user_turn_rec=user_turn_rec,
                    turn_key=clean_turn,
                    session_id=session_id,
                    tenant_id=tenant_id,
                    agent_config=agent_config,
                    t_start=t_start,
                    db_ms=0.0,
                )
                if cached is not None and cached.get("status") == "COMPLETED":
                    return cached

            intents = sorted(batch_payload.get("intents") or [], key=lambda it: int(it.get("index") or 0))
            tool_results: List[Dict[str, Any]] = []
            pending_approvals: List[Dict[str, Any]] = []
            messages = _history_turns_to_messages(hist.get("turns") or [], system_prompt=agent_config.system_prompt)
            seen_msg_exec_ids = {
                str(m.get("tool_call_id")) for m in messages if m.get("role") == "tool" and m.get("tool_call_id")
            }

            for item in intents:
                exec_id = str(item.get("tool_execution_id") or "")
                t_name = str(item.get("tool_name") or "")
                rec = model_repo.get_tool_execution_record(tenant_id, exec_id)
                if rec is None:
                    raise TextAgentError(
                        "ERR_TOOL_RECOVERY_FAILED",
                        f"Batch execution '{exec_id}' not found for tenant.",
                        status_code=404,
                    )
                if rec.get("tool_name") != t_name or rec.get("arguments_hash") != item.get("arguments_hash"):
                    raise TextAgentError(
                        "ERR_TOOL_CONFLICT",
                        f"Batch execution '{exec_id}' conflicts with recorded intent.",
                        status_code=409,
                    )
                if str(rec.get("session_id") or "") != session_id or str(rec.get("agent_id") or "") != agent_config.agent_id:
                    raise TextAgentError(
                        "ERR_TOOL_CONFLICT",
                        f"Batch execution '{exec_id}' ownership mismatch.",
                        status_code=403,
                    )

                st = str(rec.get("status") or "").upper()
                reconcile_req = bool(rec.get("reconciliation_required"))

                if st in ("UNKNOWN", "EXECUTING") or reconcile_req:
                    entry = {
                        "tool_execution_id": exec_id,
                        "tool_name": t_name,
                        "status": "UNKNOWN" if st != "EXECUTING" else "EXECUTING",
                        "reconciliation_required": True,
                        "message": rec.get("error_details") or "Execution unresolved; reconciliation required.",
                    }
                    tool_results.append(entry)
                    return {
                        "status": "UNKNOWN_RECONCILIATION_REQUIRED",
                        "session_id": session_id,
                        "tenant_id": tenant_id,
                        "agent_id": agent_config.agent_id,
                        "model_id": agent_config.model_id,
                        "reply": "Tool execution outcome is unresolved; reconciliation required before retrying.",
                        "tool_results": tool_results,
                        "pending_approvals": pending_approvals,
                    }

                if st == "PENDING_APPROVAL":
                    p_entry = {"tool_execution_id": exec_id, "tool_name": t_name, "status": "PENDING_APPROVAL"}
                    tool_results.append(p_entry)
                    pending_approvals.append(p_entry)
                    return {
                        "status": "WAITING_HUMAN_APPROVAL",
                        "session_id": session_id,
                        "tenant_id": tenant_id,
                        "agent_id": agent_config.agent_id,
                        "model_id": agent_config.model_id,
                        "reply": "Action requires human approval before execution.",
                        "tool_results": tool_results,
                        "pending_approvals": pending_approvals,
                    }

                if st == "FAILED":
                    f_entry = {
                        "tool_execution_id": exec_id,
                        "tool_name": t_name,
                        "status": "FAILED",
                        "message": rec.get("error_details") or f"Tool '{t_name}' failed.",
                    }
                    tool_results.append(f_entry)
                    return {
                        "status": "FAILED",
                        "session_id": session_id,
                        "tenant_id": tenant_id,
                        "agent_id": agent_config.agent_id,
                        "model_id": agent_config.model_id,
                        "reply": f_entry["message"],
                        "tool_results": tool_results,
                        "pending_approvals": pending_approvals,
                    }

                if st == "COMMITTED":
                    payload = rec.get("result_payload")
                    if isinstance(payload, str):
                        try:
                            payload = json.loads(payload)
                        except Exception:
                            payload = None
                    if not isinstance(payload, dict):
                        raise TextAgentError(
                            "ERR_TOOL_RESULT_UNAVAILABLE",
                            f"Committed execution '{exec_id}' lacks valid result payload.",
                            status_code=500,
                        )
                    c_entry = {
                        "tool_execution_id": exec_id,
                        "tool_name": t_name,
                        "status": "COMMITTED",
                        "result": payload,
                        "deduplicated": True,
                    }
                    tool_results.append(c_entry)
                    if exec_id not in seen_msg_exec_ids:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": exec_id,
                                "content": json.dumps(c_entry, default=str),
                            }
                        )
                        seen_msg_exec_ids.add(exec_id)
                    continue

                if st == "PENDING":
                    _, agent_config = _verify_session_and_agent(
                        tenant_id=tenant_id,
                        session_id=session_id,
                        model_repo=model_repo,
                        model_manager=model_manager,
                        strict_mode=strict_mode,
                    )
                    try:
                        exec_res = await model_manager.execute_approved_tool_execution(
                            tenant_id=tenant_id,
                            tool_execution_id=exec_id,
                            continuation_requested_by=clean_actor,
                            mcp_bridge=mcp_bridge,
                            n8n_bridge=n8n_bridge,
                            strict_mode=strict_mode,
                        )
                    except (UnauthorizedApproverError, ApprovalExpiredError, AgentConfigurationError) as exc:
                        raise TextAgentError("ERR_CONTINUATION_DENIED", scrub_sensitive_string(str(exc)), status_code=403) from exc
                    except (AmbiguousToolExecutionError, ConcurrentToolExecutionError, asyncio.TimeoutError, TimeoutError) as exc:
                        u_entry = {
                            "tool_execution_id": exec_id,
                            "tool_name": t_name,
                            "status": "UNKNOWN",
                            "reconciliation_required": True,
                            "message": scrub_sensitive_string(str(exc)),
                        }
                        tool_results.append(u_entry)
                        return {
                            "status": "UNKNOWN_RECONCILIATION_REQUIRED",
                            "session_id": session_id,
                            "tenant_id": tenant_id,
                            "agent_id": agent_config.agent_id,
                            "model_id": agent_config.model_id,
                            "reply": "Tool execution outcome is UNKNOWN; reconciliation required before retrying.",
                            "tool_results": tool_results,
                            "pending_approvals": pending_approvals,
                        }
                    except ApprovalReplayError:
                        rec2 = model_repo.get_tool_execution_record(tenant_id, exec_id)
                        exec_res = {"status": "COMMITTED", "result": (rec2 or {}).get("result_payload") or {}, "deduplicated": True}
                    except ModelManagerError as exc:
                        raise TextAgentError("ERR_CONTINUATION_DENIED", scrub_sensitive_string(str(exc)), status_code=403) from exc

                    c_entry = {
                        "tool_execution_id": exec_id,
                        "tool_name": t_name,
                        "status": str(exec_res.get("status") or "COMMITTED"),
                        "result": exec_res.get("result"),
                        "deduplicated": bool(exec_res.get("deduplicated", False)),
                    }
                    tool_results.append(c_entry)
                    model_repo.append_voice_turn(
                        tenant_id=tenant_id,
                        agent_id=agent_config.agent_id,
                        session_id=session_id,
                        idempotency_key=f"{clean_turn}:tool:{round_idx}:{exec_id}",
                        role="tool",
                        content=f"tool:{t_name}",
                        tool_execution_id=exec_id,
                        tool_result=c_entry,
                    )
                    if exec_id not in seen_msg_exec_ids:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": exec_id,
                                "content": json.dumps(c_entry, default=str),
                            }
                        )
                        seen_msg_exec_ids.add(exec_id)
                    continue

                raise TextAgentError(
                    "ERR_CONTINUATION_DENIED",
                    f"Cannot continue batch execution '{exec_id}' in state '{st}'.",
                    status_code=409,
                )

            # All intents in batch are COMMITTED: run assistant continuation
            req = ChatRequest(
                messages=messages,
                model_id=agent_config.model_id,
                tenant_id=tenant_id,
                agent_id=agent_config.agent_id,
                credential_mode=agent_config.credential_mode,
                request_id=f"{clean_turn}:cont:r{round_idx + 1}",
                tools=[],
                is_voice=False,
                session_id=session_id,
            )
            response = await model_manager.execute_chat_with_fallback(req)
            final_reply = response.content or ""

            _, agent_config = _verify_session_and_agent(
                tenant_id=tenant_id,
                session_id=session_id,
                model_repo=model_repo,
                model_manager=model_manager,
                strict_mode=strict_mode,
            )
            assistant_turn_rec = model_repo.append_voice_turn(
                tenant_id=tenant_id,
                agent_id=agent_config.agent_id,
                session_id=session_id,
                idempotency_key=f"{clean_turn}:assistant",
                role="assistant",
                content=final_reply,
            )
            if hasattr(model_repo, "append_voice_event"):
                model_repo.append_voice_event(
                    tenant_id=tenant_id,
                    agent_id=agent_config.agent_id,
                    session_id=session_id,
                    idempotency_key=f"{clean_turn}:cont_event",
                    event_type="text_batch_continued",
                    payload={
                        "turn_key": clean_turn,
                        "round_idx": round_idx,
                        "actor_id": clean_actor,
                        "tool_count": len(tool_results),
                    },
                )
            return {
                "status": "COMPLETED",
                "session_id": session_id,
                "tenant_id": tenant_id,
                "agent_id": agent_config.agent_id,
                "model_id": agent_config.model_id,
                "reply": final_reply,
                "assistant_turn_id": assistant_turn_rec.get("turn_id"),
                "tool_results": tool_results,
                "pending_approvals": pending_approvals,
            }
        finally:
            if pg_lock_conn is not None and hasattr(model_repo, "release_session_turn_lock"):
                await asyncio.to_thread(
                    model_repo.release_session_turn_lock,
                    pg_lock_conn,
                    tenant_id=tenant_id,
                    session_id=session_id,
                )

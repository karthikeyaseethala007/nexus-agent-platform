"""
Production LiveKit Room Creation, Agent Dispatch, and Session Termination.

Uses the installed `livekit.api.LiveKitAPI` SDK (`RoomService` + `AgentDispatchService`)
with bounded timeouts, atomic PostgreSQL dispatch locking (`DISPATCHING -> DISPATCHED`),
strict metadata validation, and durable PostgreSQL ownership/capacity guarantees.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from typing import Any, Callable, Dict, Optional

from livekit import api

from src.core.config_schema import (
    ConfigurationError,
    DEFAULT_LIVEKIT_AGENT_NAME,
    validate_livekit_agent_name,
)

logger = logging.getLogger("nexus.livekit_dispatch")


class LiveKitDispatchError(RuntimeError):
    """Raised when LiveKit room creation or agent dispatch fails."""


def _run_coro_sync(coro_fn: Callable[[], Any]) -> Any:
    """Runs an async coroutine safely from sync FastAPI worker threads."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_fn())
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro_fn())).result()


class LiveKitSessionDispatcher:
    """
    Production dispatcher creating LiveKit rooms and dispatching agents to assigned workers
    with authoritative server-side metadata, PostgreSQL dispatch locking, and idempotency.
    """

    def __init__(
        self,
        *,
        livekit_url: str,
        api_key: str,
        api_secret: str,
        model_repo: Any,
        agent_name: Optional[str] = None,
        timeout_sec: float = 5.0,
        api_client_factory: Optional[Callable[[str, str, str], Any]] = None,
    ) -> None:
        clean_url = (livekit_url or "").strip()
        clean_key = (api_key or "").strip()
        clean_sec = (api_secret or "").strip()
        if not clean_url or not clean_key or not clean_sec:
            raise ConfigurationError(
                "LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET are required for LiveKitSessionDispatcher."
            )
        if model_repo is None or not hasattr(model_repo, "get_agent_session_ownership"):
            raise ConfigurationError("Authoritative model_repo is required for LiveKitSessionDispatcher.")
        self._url = clean_url
        self._api_key = clean_key
        self._api_secret = clean_sec
        self.model_repo = model_repo
        self.agent_name = validate_livekit_agent_name(agent_name, strict=False) if agent_name is not None else DEFAULT_LIVEKIT_AGENT_NAME
        self.timeout_sec = float(timeout_sec)
        self._api_client_factory = api_client_factory

    def _open_api(self) -> Any:
        if self._api_client_factory is not None:
            return self._api_client_factory(self._url, self._api_key, self._api_secret)
        return api.LiveKitAPI(self._url, self._api_key, self._api_secret)

    async def _best_effort_cleanup(self, livekit_room: str, dispatch_id: Optional[str]) -> None:
        try:
            async with self._open_api() as lk:
                if dispatch_id:
                    try:
                        await asyncio.wait_for(
                            lk.agent_dispatch.delete_dispatch(dispatch_id=dispatch_id, room_name=livekit_room),
                            timeout=self.timeout_sec,
                        )
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(
                        lk.room.delete_room(api.DeleteRoomRequest(room=livekit_room)),
                        timeout=self.timeout_sec,
                    )
                except Exception:
                    pass
        except Exception:
            pass

    async def dispatch(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(payload.get("session_id") or "").strip()
        tenant_id = str(payload.get("tenant_id") or "").strip()
        agent_id = str(payload.get("agent_id") or "").strip()
        worker_id = str(payload.get("worker_id") or "").strip()
        livekit_room = str(payload.get("livekit_room") or "").strip()
        expected_gen = payload.get("fencing_generation")

        if not sid or not tenant_id or not agent_id or not worker_id or not livekit_room:
            raise LiveKitDispatchError("session_id, tenant_id, agent_id, worker_id, and livekit_room are required.")

        # 1. Atomically lock & transition dispatch_state -> DISPATCHING in PostgreSQL
        if hasattr(self.model_repo, "begin_session_dispatch"):
            try:
                claim = self.model_repo.begin_session_dispatch(
                    tenant_id=tenant_id,
                    session_id=sid,
                    agent_id=agent_id,
                    worker_id=worker_id,
                    expected_generation=int(expected_gen) if expected_gen is not None else None,
                )
            except Exception as exc:
                raise LiveKitDispatchError(str(exc)) from exc
            if claim.get("already_dispatched"):
                return {
                    "session_id": sid,
                    "livekit_room": livekit_room,
                    "dispatch_id": claim.get("dispatch_id") or "",
                    "worker_id": worker_id,
                    "deduplicated": True,
                }
            resolved_gen = int(claim["fencing_generation"])
        else:
            own = self.model_repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant_id)
            if own is None or own["agent_id"] != agent_id or own["worker_id"] != worker_id or own["lifecycle_state"] != "RESERVED":
                raise LiveKitDispatchError(f"Session '{sid}' ownership invalid for dispatch.")
            resolved_gen = int(own["fencing_generation"])

        trusted_meta = json.dumps(
            {
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "session_id": sid,
                "worker_id": worker_id,
                "fencing_generation": resolved_gen,
            },
            separators=(",", ":"),
        )

        def _mark_failed() -> None:
            if hasattr(self.model_repo, "complete_session_dispatch"):
                try:
                    self.model_repo.complete_session_dispatch(
                        tenant_id=tenant_id,
                        session_id=sid,
                        worker_id=worker_id,
                        expected_generation=resolved_gen,
                        failed=True,
                    )
                except Exception:
                    pass

        # 2. Create LiveKit room + verify/create agent dispatch
        deduplicated = False
        dispatch_id = ""
        try:
            async with self._open_api() as lk:
                try:
                    await asyncio.wait_for(
                        lk.room.create_room(api.CreateRoomRequest(name=livekit_room, metadata=trusted_meta)),
                        timeout=self.timeout_sec,
                    )
                except asyncio.TimeoutError as exc:
                    raise LiveKitDispatchError(f"Timed out creating LiveKit room '{livekit_room}'.") from exc
                except Exception as exc:
                    raise LiveKitDispatchError(
                        f"Failed to create LiveKit room '{livekit_room}': {type(exc).__name__}"
                    ) from exc

                try:
                    existing_dispatches = await asyncio.wait_for(
                        lk.agent_dispatch.list_dispatch(room_name=livekit_room),
                        timeout=self.timeout_sec,
                    )
                except asyncio.TimeoutError as exc:
                    raise LiveKitDispatchError(f"Timed out listing LiveKit dispatches for '{livekit_room}'.") from exc
                except Exception:
                    existing_dispatches = []

                matching = None
                for d in existing_dispatches or []:
                    d_agent = (getattr(d, "agent_name", "") or "").strip()
                    raw_d_meta = (getattr(d, "metadata", "") or "").strip()
                    # LiveKit SFU >=1.13 auto-creates an implicit JT_ROOM dispatch with empty agent_name and metadata
                    if not d_agent and not raw_d_meta:
                        continue
                    try:
                        d_meta = json.loads(raw_d_meta or "{}")
                    except Exception:
                        d_meta = {}
                    if d_meta.get("session_id") == sid or d_agent == self.agent_name or raw_d_meta:
                        # Any existing dispatch in this session's room must match ALL trusted fields & generation
                        if (
                            d_meta.get("session_id") != sid
                            or d_meta.get("tenant_id") != tenant_id
                            or d_meta.get("agent_id") != agent_id
                            or d_meta.get("worker_id") != worker_id
                            or d_meta.get("fencing_generation") != resolved_gen
                        ):
                            raise LiveKitDispatchError(
                                f"Mismatched or stale dispatch metadata in room '{livekit_room}' for session '{sid}'."
                            )
                        matching = d
                        break

                if matching is not None:
                    dispatch_id = getattr(matching, "id", "") or ""
                    deduplicated = True
                else:
                    try:
                        created = await asyncio.wait_for(
                            lk.agent_dispatch.create_dispatch(
                                api.CreateAgentDispatchRequest(
                                    agent_name=self.agent_name,
                                    room=livekit_room,
                                    metadata=trusted_meta,
                                )
                            ),
                            timeout=self.timeout_sec,
                        )
                        dispatch_id = getattr(created, "id", "") or ""
                    except asyncio.TimeoutError as exc:
                        raise LiveKitDispatchError(f"Timed out dispatching agent to room '{livekit_room}'.") from exc
                    except Exception as exc:
                        raise LiveKitDispatchError(
                            f"Failed to dispatch agent to room '{livekit_room}': {type(exc).__name__}"
                        ) from exc
        except Exception:
            _mark_failed()
            raise

        # 3. Finalize DISPATCHED in PostgreSQL; abort & clean up if terminated/fenced mid-flight
        if hasattr(self.model_repo, "complete_session_dispatch"):
            try:
                self.model_repo.complete_session_dispatch(
                    tenant_id=tenant_id,
                    session_id=sid,
                    worker_id=worker_id,
                    expected_generation=resolved_gen,
                    dispatch_id=dispatch_id,
                    failed=False,
                )
            except Exception as exc:
                await self._best_effort_cleanup(livekit_room, dispatch_id)
                raise LiveKitDispatchError(str(exc)) from exc

        if hasattr(self.model_repo, "append_voice_event"):
            try:
                self.model_repo.append_voice_event(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    session_id=sid,
                    idempotency_key=f"lk-dispatch-{sid}",
                    event_type="livekit_dispatched",
                    payload={
                        "livekit_room": livekit_room,
                        "dispatch_id": dispatch_id,
                        "worker_id": worker_id,
                        "deduplicated": deduplicated,
                    },
                )
            except Exception:
                pass

        return {
            "session_id": sid,
            "livekit_room": livekit_room,
            "dispatch_id": dispatch_id,
            "worker_id": worker_id,
            "deduplicated": deduplicated,
        }

    def __call__(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return _run_coro_sync(lambda: self.dispatch(payload))


def _is_not_found_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "not found" in msg
        or "not_found" in msg
        or "does not exist" in msg
        or "no such" in msg
    )


def _dispatch_matches_session(
    dispatch_obj: Any,
    *,
    tenant_id: str,
    session_id: str,
    fencing_generation: Optional[int] = None,
    expected_dispatch_id: Optional[str] = None,
) -> bool:
    raw_meta = getattr(dispatch_obj, "metadata", "")
    parsed_meta: Optional[Dict[str, Any]] = None
    if isinstance(raw_meta, dict):
        parsed_meta = raw_meta
    elif isinstance(raw_meta, str) and raw_meta.strip():
        try:
            loaded = json.loads(raw_meta)
            if isinstance(loaded, dict):
                parsed_meta = loaded
        except Exception:
            parsed_meta = None

    if parsed_meta is not None:
        if parsed_meta.get("session_id") != session_id or parsed_meta.get("tenant_id") != tenant_id:
            return False
        if fencing_generation is not None and parsed_meta.get("fencing_generation") is not None:
            try:
                if int(parsed_meta["fencing_generation"]) != int(fencing_generation):
                    return False
            except Exception:
                return False
        return True

    did = getattr(dispatch_obj, "id", "") or ""
    return bool(expected_dispatch_id and did and did == expected_dispatch_id)


class LiveKitSessionTerminator:
    """
    Production session terminator releasing durable PostgreSQL ownership/capacity
    exactly once and serializing durable, lease-fenced LiveKit room/dispatch cleanup.
    """

    def __init__(
        self,
        *,
        livekit_url: str,
        api_key: str,
        api_secret: str,
        model_repo: Any,
        room_prefix_fn: Optional[Callable[[str], str]] = None,
        timeout_sec: float = 5.0,
        api_client_factory: Optional[Callable[[str, str, str], Any]] = None,
        cleanup_owner: Optional[str] = None,
        lease_ttl_sec: float = 15.0,
        backoff_sec: float = 1.0,
        max_attempts: int = 5,
    ) -> None:
        clean_url = (livekit_url or "").strip()
        clean_key = (api_key or "").strip()
        clean_sec = (api_secret or "").strip()
        if not clean_url or not clean_key or not clean_sec:
            raise ConfigurationError(
                "LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET are required for LiveKitSessionTerminator."
            )
        if model_repo is None or not hasattr(model_repo, "get_agent_session_ownership"):
            raise ConfigurationError("Authoritative model_repo is required for LiveKitSessionTerminator.")
        self._url = clean_url
        self._api_key = clean_key
        self._api_secret = clean_sec
        self.model_repo = model_repo
        self._room_prefix_fn = room_prefix_fn
        self.timeout_sec = float(timeout_sec)
        self._api_client_factory = api_client_factory
        self._cleanup_owner = (cleanup_owner or "").strip() or f"term-{uuid.uuid4().hex[:10]}"
        self.lease_ttl_sec = float(lease_ttl_sec)
        self.backoff_sec = float(backoff_sec)
        self.max_attempts = int(max_attempts)
        self._locks_guard = threading.Lock()
        self._session_locks: Dict[str, threading.Lock] = {}

    def _get_session_lock(self, tenant_id: str, session_id: str) -> threading.Lock:
        key = f"{tenant_id}:{session_id}"
        with self._locks_guard:
            if key not in self._session_locks:
                self._session_locks[key] = threading.Lock()
            return self._session_locks[key]

    def _open_api(self) -> Any:
        if self._api_client_factory is not None:
            return self._api_client_factory(self._url, self._api_key, self._api_secret)
        return api.LiveKitAPI(self._url, self._api_key, self._api_secret)

    def _room_name_for(self, tenant_id: str, session_id: str) -> str:
        if self._room_prefix_fn is not None:
            return f"{self._room_prefix_fn(tenant_id)}{session_id}"
        return f"tenant-{tenant_id}__{session_id}"

    async def _execute_remote_cleanup(
        self,
        *,
        tenant_id: str,
        session_id: str,
        livekit_room: str,
        fencing_generation: Optional[int] = None,
        expected_dispatch_id: Optional[str] = None,
        claim: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        if claim is not None:
            if (
                claim.get("tenant_id") != tenant_id
                or claim.get("session_id") != session_id
                or (claim.get("cleanup_room") and claim.get("cleanup_room") != livekit_room)
            ):
                return "cleanup_target_mismatch"

        cleanup_error: Optional[str] = None
        try:
            async with self._open_api() as lk:
                try:
                    dispatches = await asyncio.wait_for(
                        lk.agent_dispatch.list_dispatch(room_name=livekit_room),
                        timeout=self.timeout_sec,
                    )
                    for d in dispatches or []:
                        did = getattr(d, "id", "") or ""
                        if not did:
                            continue
                        if not _dispatch_matches_session(
                            d,
                            tenant_id=tenant_id,
                            session_id=session_id,
                            fencing_generation=fencing_generation,
                            expected_dispatch_id=expected_dispatch_id,
                        ):
                            logger.warning(
                                "Skipping unmatched LiveKit dispatch %s in room %s during cleanup of session %s",
                                did,
                                livekit_room,
                                session_id,
                            )
                            continue
                        try:
                            await asyncio.wait_for(
                                lk.agent_dispatch.delete_dispatch(dispatch_id=did, room_name=livekit_room),
                                timeout=self.timeout_sec,
                            )
                        except Exception as exc:
                            if not _is_not_found_error(exc):
                                err_tag = f"dispatch_cleanup:{type(exc).__name__}"
                                cleanup_error = f"{cleanup_error};{err_tag}" if cleanup_error else err_tag
                except Exception as exc:
                    if not _is_not_found_error(exc):
                        cleanup_error = f"dispatch_cleanup:{type(exc).__name__}"

                try:
                    await asyncio.wait_for(
                        lk.room.delete_room(api.DeleteRoomRequest(room=livekit_room)),
                        timeout=self.timeout_sec,
                    )
                except Exception as exc:
                    if not _is_not_found_error(exc):
                        err_tag = f"room_delete:{type(exc).__name__}"
                        cleanup_error = f"{cleanup_error};{err_tag}" if cleanup_error else err_tag
        except Exception as exc:
            cleanup_error = f"livekit_api:{type(exc).__name__}"
        return cleanup_error

    async def terminate(self, tenant_id: str, session_id: str, *, reason: str = "USER_ENDED") -> Dict[str, Any]:
        lock = self._get_session_lock(tenant_id, session_id)
        acquired = await asyncio.to_thread(lock.acquire, True, self.timeout_sec)
        if not acquired:
            return {"status": "cleanup_in_progress", "session_id": session_id}
        try:
            own = self.model_repo.get_agent_session_ownership(session_id=session_id, tenant_id=tenant_id)
            if own is None:
                return {"status": "not_found", "session_id": session_id}

            rel = self.model_repo.release_worker_session(
                session_id=session_id,
                tenant_id=tenant_id,
                agent_id=own["agent_id"],
                worker_id=own["worker_id"],
                reason=reason,
            )

            livekit_room = self._room_name_for(tenant_id, session_id)
            durable_tracking = (
                hasattr(self.model_repo, "schedule_livekit_cleanup")
                and hasattr(self.model_repo, "claim_livekit_cleanup")
                and hasattr(self.model_repo, "complete_livekit_cleanup")
            )
            claim: Optional[Dict[str, Any]] = None
            if durable_tracking:
                self.model_repo.schedule_livekit_cleanup(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    cleanup_room=livekit_room,
                    dispatch_id=own.get("dispatch_id"),
                )
                claim = self.model_repo.claim_livekit_cleanup(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    cleanup_owner=self._cleanup_owner,
                    lease_ttl_sec=self.lease_ttl_sec,
                    max_attempts=self.max_attempts,
                )
                if not claim.get("claimed"):
                    reason_tag = claim.get("reason", "")
                    if reason_tag == "IN_PROGRESS_BY_OTHER":
                        return {
                            "status": "cleanup_in_progress",
                            "session_id": session_id,
                            "ownership": rel,
                            "livekit_room": livekit_room,
                            "cleanup_state": "IN_PROGRESS",
                        }
                    return {
                        "status": "terminated",
                        "ownership": rel,
                        "livekit_room": livekit_room,
                        "room_cleanup_error": None,
                        "cleanup_state": reason_tag,
                    }

            cleanup_error = await self._execute_remote_cleanup(
                tenant_id=tenant_id,
                session_id=session_id,
                livekit_room=livekit_room,
                fencing_generation=claim.get("fencing_generation") if claim else own.get("fencing_generation"),
                expected_dispatch_id=claim.get("dispatch_id") if claim else own.get("dispatch_id"),
                claim=claim,
            )

            if durable_tracking and claim is not None:
                self.model_repo.complete_livekit_cleanup(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    cleanup_owner=self._cleanup_owner,
                    success=(cleanup_error is None),
                    error=cleanup_error,
                    backoff_sec=self.backoff_sec,
                    max_attempts=self.max_attempts,
                )

            if cleanup_error and hasattr(self.model_repo, "append_voice_event"):
                try:
                    self.model_repo.append_voice_event(
                        tenant_id=tenant_id,
                        agent_id=own["agent_id"],
                        session_id=session_id,
                        idempotency_key=f"lk-cleanup-err-{session_id}",
                        event_type="livekit_cleanup_warning",
                        payload={"livekit_room": livekit_room, "error": cleanup_error},
                    )
                except Exception:
                    pass

            return {
                "status": "terminated",
                "ownership": rel,
                "livekit_room": livekit_room,
                "room_cleanup_error": cleanup_error,
            }
        finally:
            lock.release()

    async def recover_abandoned_cleanups(
        self,
        *,
        tenant_id: Optional[str] = None,
        batch_size: int = 50,
    ) -> Dict[str, Any]:
        """Discovers and recovers pending, failed-retryable, or lease-expired LiveKit cleanups."""
        if not hasattr(self.model_repo, "list_abandoned_livekit_cleanups"):
            return {"examined_count": 0, "recovered_count": 0, "failed_count": 0, "skipped_count": 0, "items": []}

        rows = self.model_repo.list_abandoned_livekit_cleanups(
            tenant_id=tenant_id,
            batch_size=batch_size,
        )
        recovered = 0
        failed = 0
        skipped = 0
        items = []

        for row in rows:
            t_id = row["tenant_id"]
            s_id = row["session_id"]
            claim = self.model_repo.claim_livekit_cleanup(
                tenant_id=t_id,
                session_id=s_id,
                cleanup_owner=self._cleanup_owner,
                lease_ttl_sec=self.lease_ttl_sec,
                max_attempts=self.max_attempts,
            )
            if not claim.get("claimed"):
                skipped += 1
                items.append({"tenant_id": t_id, "session_id": s_id, "status": "skipped", "reason": claim.get("reason")})
                continue

            expected_room = self._room_name_for(t_id, s_id)
            cleanup_error = await self._execute_remote_cleanup(
                tenant_id=t_id,
                session_id=s_id,
                livekit_room=expected_room,
                fencing_generation=claim.get("fencing_generation"),
                expected_dispatch_id=claim.get("dispatch_id"),
                claim=claim,
            )
            comp = self.model_repo.complete_livekit_cleanup(
                tenant_id=t_id,
                session_id=s_id,
                cleanup_owner=self._cleanup_owner,
                success=(cleanup_error is None),
                error=cleanup_error,
                backoff_sec=self.backoff_sec,
                max_attempts=self.max_attempts,
            )
            if cleanup_error is None:
                recovered += 1
                items.append({"tenant_id": t_id, "session_id": s_id, "status": "recovered", "cleanup_state": comp.get("cleanup_state")})
            else:
                failed += 1
                items.append({"tenant_id": t_id, "session_id": s_id, "status": "failed", "cleanup_state": comp.get("cleanup_state"), "error": cleanup_error})

        return {
            "examined_count": len(rows),
            "recovered_count": recovered,
            "failed_count": failed,
            "skipped_count": skipped,
            "items": items,
        }

    def __call__(self, tenant_id: str, session_id: str) -> Dict[str, Any]:
        return _run_coro_sync(lambda: self.terminate(tenant_id, session_id))

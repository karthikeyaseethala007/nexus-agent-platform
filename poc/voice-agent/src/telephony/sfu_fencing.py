"""
SFU Participant Identity & Distributed Takeover Eviction Protocol (Phase 3B.2.7).

Provides:
- Deterministic, PII-free, collision-resistant generation-scoped LiveKit participant identities.
- Explicit durable takeover state machine:
  ACTIVE_OLD -> TAKEOVER_PENDING -> EVICTION_REQUESTED -> EVICTION_CONFIRMED -> ACTIVE_NEW
- Official LiveKit Server RoomService Twirp client wrapper (`RemoveParticipant` + `ListParticipants`
  absence verification) with bounded retries, idempotent reconciliation, and sanitized errors.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
import hashlib
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Protocol, Tuple

from livekit import api

from src.core.observability import scrub_sensitive_string

logger = logging.getLogger("nexus.telephony.sfu_fencing")

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]{3,64}$")


class TakeoverState(str, Enum):
    ACTIVE_OLD = "ACTIVE_OLD"
    TAKEOVER_PENDING = "TAKEOVER_PENDING"
    EVICTION_REQUESTED = "EVICTION_REQUESTED"
    EVICTION_CONFIRMED = "EVICTION_CONFIRMED"
    SFU_OLD_GENERATION_FENCED = "SFU_OLD_GENERATION_FENCED"
    CARRIER_OLD_SESSION_CLOSED = "CARRIER_OLD_SESSION_CLOSED"
    EDGE_NEW_SESSION_RESERVED = "EDGE_NEW_SESSION_RESERVED"
    WORKER_NEW_GENERATION_AUTHORIZED = "WORKER_NEW_GENERATION_AUTHORIZED"
    ACTIVE_NEW = "ACTIVE_NEW"


VALID_TAKEOVER_TRANSITIONS: Dict[TakeoverState, Tuple[TakeoverState, ...]] = {
    TakeoverState.ACTIVE_OLD: (TakeoverState.TAKEOVER_PENDING,),
    TakeoverState.TAKEOVER_PENDING: (
        TakeoverState.EVICTION_REQUESTED,
        TakeoverState.EVICTION_CONFIRMED,
        TakeoverState.SFU_OLD_GENERATION_FENCED,
    ),
    TakeoverState.EVICTION_REQUESTED: (
        TakeoverState.EVICTION_REQUESTED,
        TakeoverState.EVICTION_CONFIRMED,
        TakeoverState.SFU_OLD_GENERATION_FENCED,
    ),
    TakeoverState.EVICTION_CONFIRMED: (TakeoverState.ACTIVE_NEW,),
    TakeoverState.SFU_OLD_GENERATION_FENCED: (
        TakeoverState.CARRIER_OLD_SESSION_CLOSED,
        TakeoverState.ACTIVE_NEW,
    ),
    TakeoverState.CARRIER_OLD_SESSION_CLOSED: (TakeoverState.EDGE_NEW_SESSION_RESERVED,),
    TakeoverState.EDGE_NEW_SESSION_RESERVED: (TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED,),
    TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED: (TakeoverState.ACTIVE_NEW,),
    TakeoverState.ACTIVE_NEW: (TakeoverState.TAKEOVER_PENDING, TakeoverState.ACTIVE_NEW),
}


def build_generation_isolated_room_name(
    tenant_id: str,
    carrier: str,
    call_sid: str,
    fencing_generation: int,
) -> str:
    """
    Builds an opaque, PII-free, tenant-blind generation-isolated LiveKit room name:
    `nxrm-<12hex_tenant_hash>-<16hex_session_hash>-g<gen>` (`[a-z0-9-]`, <= 48 chars).
    Exposes neither raw `tenant_id` nor `call_sid` / phone numbers in room metadata.
    """
    clean_tenant = (tenant_id or "").strip()
    clean_carrier = (carrier or "").strip().lower()
    clean_sid = (call_sid or "").strip()
    gen = int(fencing_generation)
    if not clean_tenant or not clean_carrier or not clean_sid:
        raise ValueError("tenant_id, carrier, and call_sid are required.")
    if gen < 1:
        raise ValueError("fencing_generation must be >= 1.")
    t_digest = hashlib.sha256(clean_tenant.encode("utf-8")).hexdigest()[:12]
    s_digest = hashlib.sha256(f"{clean_tenant}|{clean_carrier}|{clean_sid}".encode("utf-8")).hexdigest()[:16]
    room = f"nxrm-{t_digest}-{s_digest}-g{gen}"
    if not _SAFE_ID_RE.match(room):
        raise ValueError(f"Derived invalid isolated room name '{room}'.")
    return room


def build_livekit_room_name(tenant_id: str, call_sid: str) -> str:
    """
    Constructs a tenant-prefixed, PII-free LiveKit room name satisfying `[a-zA-Z0-9_-]{3,64}`
    and matching `_tenant_room_prefix(tenant_id)` in `src.web.server`.
    """
    clean_tenant = (tenant_id or "").strip()
    clean_sid = (call_sid or "").strip()
    if not clean_tenant:
        raise ValueError("tenant_id is required to build LiveKit room name.")
    if not clean_sid:
        raise ValueError("call_sid is required to build LiveKit room name.")

    tenant_slug = re.sub(r"[^a-zA-Z0-9_\-]", "-", clean_tenant)[:24]
    prefix = f"nexus-voice-{tenant_slug}-"
    sid_safe = re.sub(r"[^a-zA-Z0-9_\-]", "-", clean_sid)
    candidate = f"{prefix}{sid_safe}"
    if len(candidate) <= 64 and _SAFE_ID_RE.match(candidate):
        return candidate
    sid_digest = hashlib.sha256(f"{clean_tenant}|{clean_sid}".encode("utf-8")).hexdigest()[:16]
    return f"{prefix}{sid_safe[: max(4, 64 - len(prefix) - 17)]}-{sid_digest}"[:64]


def build_livekit_participant_identity(
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    fencing_generation: int,
) -> str:
    """
    Builds a deterministic, collision-resistant, PII-free LiveKit participant identity scoped to
    `(tenant_id, carrier, call_sid, owner_id, fencing_generation)`.
    Format: `nx-<2char_carrier>-<16hex_sha256>-g<gen>` (strictly `[a-z0-9-]`, <= 40 chars).
    """
    clean_tenant = (tenant_id or "").strip()
    clean_carrier = (carrier or "").strip().lower()
    clean_sid = (call_sid or "").strip()
    clean_owner = (owner_id or "").strip()
    gen = int(fencing_generation)
    if not clean_tenant or not clean_carrier or not clean_sid or not clean_owner:
        raise ValueError("tenant_id, carrier, call_sid, and owner_id are all required for participant identity.")
    if gen < 1:
        raise ValueError("fencing_generation must be >= 1.")

    if clean_carrier == "twilio":
        tag = "tw"
    elif clean_carrier == "exotel":
        tag = "ex"
    else:
        alnum = re.sub(r"[^a-z0-9]", "", clean_carrier)
        tag = (alnum[:2] or "lk").ljust(2, "x")

    canonical = f"{clean_tenant}|{clean_carrier}|{clean_sid}|{clean_owner}|{gen}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    identity = f"nx-{tag}-{digest}-g{gen}"
    if not _SAFE_ID_RE.match(identity):
        raise ValueError(f"Derived invalid participant identity '{identity}'.")
    return identity


def normalize_livekit_http_base(livekit_url: str) -> str:
    clean_url = (livekit_url or "").strip()
    if not clean_url:
        raise ValueError("LiveKit URL is required.")
    if clean_url.startswith("wss://"):
        return ("https://" + clean_url[len("wss://"):]).rstrip("/")
    if clean_url.startswith("ws://"):
        return ("http://" + clean_url[len("ws://"):]).rstrip("/")
    if clean_url.startswith(("http://", "https://")):
        return clean_url.rstrip("/")
    raise ValueError("Unsupported LiveKit URL scheme.")


def parse_pending_eviction_identities(raw: Any) -> List[Dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return []
        items = parsed if isinstance(parsed, list) else []
    else:
        return []
    result: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        ident = str(entry.get("identity") or "").strip()
        if not ident or ident in seen:
            continue
        seen.add(ident)
        try:
            gen = int(entry.get("generation") or 0)
        except (TypeError, ValueError):
            gen = 0
        result.append(
            {
                "owner_id": str(entry.get("owner_id") or "").strip(),
                "generation": gen,
                "identity": ident,
                "room": str(entry.get("room") or "").strip(),
            }
        )
    return result


class LiveKitEvictionError(RuntimeError):
    """Fail-closed exception raised when stale SFU participant eviction cannot be confirmed."""


class LiveKitRoomAdmin(Protocol):
    async def remove_participant(self, room: str, identity: str, *, timeout_sec: float = 2.0) -> None:
        ...

    async def list_participants(self, room: str, *, timeout_sec: float = 2.0) -> List[str]:
        ...


class LiveKitSDKRoomAdmin:
    """Official `livekit.api.LiveKitAPI` Twirp client adapter for participant eviction and room isolation."""

    is_mock: bool = False

    def __init__(self, *, livekit_url: str, api_key: str, api_secret: str) -> None:
        self.http_base = normalize_livekit_http_base(livekit_url)
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip()
        if not self.api_key or not self.api_secret:
            raise ValueError("LIVEKIT_API_KEY and LIVEKIT_API_SECRET are required for LiveKitSDKRoomAdmin.")

    async def remove_participant(self, room: str, identity: str, *, timeout_sec: float = 2.0) -> None:
        lk_api = api.LiveKitAPI(self.http_base, self.api_key, self.api_secret)
        try:
            try:
                await asyncio.wait_for(
                    lk_api.room.remove_participant(
                        api.RoomParticipantIdentity(room=room, identity=identity)
                    ),
                    timeout=timeout_sec,
                )
            except Exception as exc:
                if getattr(exc, "code", None) == "not_found" or getattr(exc, "status", None) == 404:
                    return
                raise
        finally:
            await lk_api.aclose()

    async def list_participants(self, room: str, *, timeout_sec: float = 2.0) -> List[str]:
        lk_api = api.LiveKitAPI(self.http_base, self.api_key, self.api_secret)
        try:
            try:
                resp = await asyncio.wait_for(
                    lk_api.room.list_participants(api.ListParticipantsRequest(room=room)),
                    timeout=timeout_sec,
                )
                return [str(p.identity) for p in getattr(resp, "participants", [])]
            except Exception as exc:
                if getattr(exc, "code", None) == "not_found" or getattr(exc, "status", None) == 404:
                    return []
                raise
        finally:
            await lk_api.aclose()

    async def create_room(
        self,
        room: str,
        *,
        empty_timeout: int = 120,
        departure_timeout: int = 20,
        timeout_sec: float = 2.0,
    ) -> None:
        lk_api = api.LiveKitAPI(self.http_base, self.api_key, self.api_secret)
        try:
            await asyncio.wait_for(
                lk_api.room.create_room(
                    api.CreateRoomRequest(
                        name=room,
                        empty_timeout=int(empty_timeout),
                        departure_timeout=int(departure_timeout),
                    )
                ),
                timeout=timeout_sec,
            )
        finally:
            await lk_api.aclose()

    async def delete_room(self, room: str, *, timeout_sec: float = 2.0) -> None:
        lk_api = api.LiveKitAPI(self.http_base, self.api_key, self.api_secret)
        try:
            try:
                await asyncio.wait_for(
                    lk_api.room.delete_room(api.DeleteRoomRequest(room=room)),
                    timeout=timeout_sec,
                )
            except Exception as exc:
                if getattr(exc, "code", None) == "not_found" or getattr(exc, "status", None) == 404:
                    return
                raise
        finally:
            await lk_api.aclose()

    async def list_rooms(self, names: Optional[List[str]] = None, *, timeout_sec: float = 2.0) -> List[str]:
        lk_api = api.LiveKitAPI(self.http_base, self.api_key, self.api_secret)
        try:
            req = api.ListRoomsRequest(names=list(names)) if names else api.ListRoomsRequest()
            resp = await asyncio.wait_for(lk_api.room.list_rooms(req), timeout=timeout_sec)
            return [str(r.name) for r in getattr(resp, "rooms", [])]
        finally:
            await lk_api.aclose()


def mint_worker_livekit_jwt(
    *,
    api_key: str,
    api_secret: str,
    room: str,
    participant_identity: str,
    ttl_seconds: int = 120,
    participant_name: str = "Nexus Media Worker",
) -> str:
    """
    Mints a least-privileged, short-TTL LiveKit participant token locked strictly to
    `(room, participant_identity)`. No admin, list, create, or wildcard grants.
    """
    if not api_key or not api_secret or not room or not participant_identity:
        raise ValueError("api_key, api_secret, room, and participant_identity are required.")
    if ttl_seconds <= 0 or ttl_seconds > 300:
        raise ValueError("ttl_seconds must be within (0, 300].")
    if not _SAFE_ID_RE.match(participant_identity):
        raise ValueError("Invalid LiveKit participant_identity format.")
    tok = (
        api.AccessToken(api_key=api_key, api_secret=api_secret)
        .with_identity(participant_identity)
        .with_name(participant_name[:64])
        .with_ttl(timedelta(seconds=int(ttl_seconds)))
        .with_grants(
            api.VideoGrants(
                room_create=False,
                room_list=False,
                room_admin=False,
                room_record=False,
                ingress_admin=False,
                hidden=False,
                recorder=False,
                room_join=True,
                room=room,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
                can_update_own_metadata=False,
            )
        )
    )
    return tok.to_jwt()


@dataclass(frozen=True)
class EvictionResult:
    confirmed: bool
    takeover_state: str
    evicted_identities: Tuple[str, ...]
    remaining_identities: Tuple[str, ...]
    attempts: int
    requested_at: float
    confirmed_at: Optional[float] = None
    absent_observed_at: Optional[float] = None
    error: Optional[str] = None


class SfuEvictionCoordinator:
    """
    Coordinates durable takeover eviction against PostgreSQL/SQLite repository and LiveKit SFU.

    Guarantees:
    - Never marks eviction confirmed on `RemoveParticipant` RPC success alone: always polls
      `ListParticipants` to confirm absence of all prior-generation identities.
    - Never targets identities with `generation >= caller_generation`.
    - Fails closed if previous participant metadata is missing when prior generation may exist,
      or when DB or SFU returns timeout / error / lingering presence.
    """

    def __init__(
        self,
        *,
        repo: Any,
        room_admin: LiveKitRoomAdmin,
        max_attempts: int = 3,
        poll_attempts: int = 5,
        poll_interval_sec: float = 0.05,
        rpc_timeout_sec: float = 2.0,
        isolate_rooms: bool = False,
        auto_create_target_room: bool = False,
    ) -> None:
        if max_attempts < 1 or poll_attempts < 1:
            raise ValueError("max_attempts and poll_attempts must be >= 1.")
        self.repo = repo
        self.room_admin = room_admin
        self.max_attempts = int(max_attempts)
        self.poll_attempts = int(poll_attempts)
        self.poll_interval_sec = float(poll_interval_sec)
        self.rpc_timeout_sec = float(rpc_timeout_sec)
        self.isolate_rooms = bool(isolate_rooms)
        self.auto_create_target_room = bool(auto_create_target_room)

    @property
    def is_mock(self) -> bool:
        return bool(getattr(self.room_admin, "is_mock", False))

    @classmethod
    def from_env(
        cls,
        *,
        repo: Any,
        livekit_url: str,
        api_key: str,
        api_secret: str,
        **kwargs: Any,
    ) -> "SfuEvictionCoordinator":
        return cls(
            repo=repo,
            room_admin=LiveKitSDKRoomAdmin(livekit_url=livekit_url, api_key=api_key, api_secret=api_secret),
            **kwargs,
        )

    def _collect_target_entries(
        self,
        reservation: Any,
        expected_generation: int,
        default_room: str,
    ) -> List[Tuple[str, str]]:
        entries: List[Tuple[str, str]] = []
        seen: set[str] = set()
        pending = parse_pending_eviction_identities(getattr(reservation, "pending_eviction_identities", None))
        for item in pending:
            ident = item["identity"]
            gen = int(item.get("generation") or 0)
            rm = str(item.get("room") or getattr(reservation, "prev_livekit_room", None) or default_room).strip()
            if gen < expected_generation and ident and ident not in seen:
                seen.add(ident)
                entries.append((ident, rm))

        prev_ident = str(getattr(reservation, "prev_participant_identity", None) or "").strip()
        prev_gen = getattr(reservation, "prev_fencing_generation", None)
        prev_rm = str(getattr(reservation, "prev_livekit_room", None) or default_room).strip()
        if prev_ident and prev_ident not in seen:
            if prev_gen is None or int(prev_gen) < expected_generation:
                seen.add(prev_ident)
                entries.append((prev_ident, prev_rm))

        # Fail closed if an earlier generation existed without recoverable identity metadata
        takeover_state = str(getattr(reservation, "takeover_state", "") or "")
        if not entries and takeover_state in (
            TakeoverState.TAKEOVER_PENDING.value,
            TakeoverState.EVICTION_REQUESTED.value,
            TakeoverState.ACTIVE_OLD.value,
        ):
            raise LiveKitEvictionError("MISSING_PREVIOUS_PARTICIPANT_METADATA")
        return entries

    def _collect_targets(self, reservation: Any, expected_generation: int) -> List[str]:
        default_rm = str(getattr(reservation, "livekit_room", None) or "").strip()
        return [ident for ident, _ in self._collect_target_entries(reservation, expected_generation, default_rm)]

    async def execute_takeover_eviction(
        self,
        *,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: int,
        livekit_room: Optional[str] = None,
        activate: bool = True,
    ) -> EvictionResult:
        res = self.repo.get_stream_reservation(tenant_id, carrier, call_sid)
        if res is None:
            raise LiveKitEvictionError("RESERVATION_MISSING")
        if res.owner_id != owner_id or int(res.fencing_generation) != int(expected_generation):
            raise LiveKitEvictionError("STALE_OR_WRONG_TAKEOVER_OWNER")
        if res.state != "ACTIVE" or res.lease_expires_at <= time.time():
            raise LiveKitEvictionError("RESERVATION_INACTIVE_OR_EXPIRED")

        target_room = (livekit_room or getattr(res, "livekit_room", None) or build_livekit_room_name(tenant_id, call_sid)).strip()

        if res.takeover_state in (
            TakeoverState.EVICTION_CONFIRMED.value,
            TakeoverState.SFU_OLD_GENERATION_FENCED.value,
            TakeoverState.ACTIVE_NEW.value,
        ):
            pending = parse_pending_eviction_identities(getattr(res, "pending_eviction_identities", None))
            if not pending:
                if self.auto_create_target_room and hasattr(self.room_admin, "create_room"):
                    await self.room_admin.create_room(target_room, timeout_sec=self.rpc_timeout_sec)
                now_ts = time.time()
                return EvictionResult(
                    confirmed=True,
                    takeover_state=res.takeover_state,
                    evicted_identities=(),
                    remaining_identities=(),
                    attempts=int(getattr(res, "eviction_attempts", 0) or 0),
                    requested_at=float(getattr(res, "eviction_requested_at", None) or now_ts),
                    confirmed_at=float(getattr(res, "eviction_confirmed_at", None) or now_ts),
                    absent_observed_at=now_ts,
                )

        target_entries = self._collect_target_entries(res, int(expected_generation), target_room)
        targets = [ident for ident, _ in target_entries]
        old_rooms = sorted({rm for _, rm in target_entries if rm and rm != target_room})
        requested_at = time.time()

        last_err: Optional[str] = None
        last_remaining: Tuple[str, ...] = tuple(targets)
        attempts_used = 0

        for attempt in range(1, self.max_attempts + 1):
            attempts_used = attempt
            ok_req, req_res, req_err = self.repo.mark_stream_eviction_requested(
                tenant_id,
                carrier,
                call_sid,
                owner_id,
                expected_generation=int(expected_generation),
            )
            if not ok_req:
                err_code = scrub_sensitive_string(str(req_err or "EVICTION_REQUEST_DB_REJECTED"))[:120]
                raise LiveKitEvictionError(err_code)

            try:
                for old_ident, old_rm in target_entries:
                    await self.room_admin.remove_participant(
                        old_rm or target_room, old_ident, timeout_sec=self.rpc_timeout_sec
                    )
                if self.isolate_rooms and old_rooms and hasattr(self.room_admin, "delete_room"):
                    for old_rm in old_rooms:
                        await self.room_admin.delete_room(old_rm, timeout_sec=self.rpc_timeout_sec)
            except Exception as exc:
                last_err = f"remove_participant:{type(exc).__name__}"
                self.repo.record_stream_eviction_failure(
                    tenant_id, carrier, call_sid, owner_id, int(expected_generation), last_err
                )
                continue

            # Independent presence check: RemoveParticipant/DeleteRoom RPC return alone never proves absence
            absent_confirmed = False
            absent_ts: Optional[float] = None
            for _poll in range(self.poll_attempts):
                try:
                    still: List[str] = []
                    checked_rooms = sorted({rm or target_room for _, rm in target_entries})
                    present_by_room: Dict[str, set[str]] = {}
                    for rm in checked_rooms:
                        present_by_room[rm] = set(
                            await self.room_admin.list_participants(rm, timeout_sec=self.rpc_timeout_sec)
                        )
                    for ident, rm in target_entries:
                        eff_rm = rm or target_room
                        if ident in present_by_room.get(eff_rm, set()):
                            still.append(ident)
                    if self.isolate_rooms and old_rooms and hasattr(self.room_admin, "list_rooms"):
                        existing_old = await self.room_admin.list_rooms(old_rooms, timeout_sec=self.rpc_timeout_sec)
                        if any(r in old_rooms for r in existing_old):
                            still.extend([f"room:{r}" for r in existing_old if r in old_rooms])
                    last_remaining = tuple(still)
                    if not still:
                        absent_confirmed = True
                        absent_ts = time.time()
                        break
                except Exception as exc:
                    last_err = f"list_participants:{type(exc).__name__}"
                    self.repo.record_stream_eviction_failure(
                        tenant_id, carrier, call_sid, owner_id, int(expected_generation), last_err
                    )
                await asyncio.sleep(self.poll_interval_sec)

            if absent_confirmed:
                if self.auto_create_target_room and hasattr(self.room_admin, "create_room"):
                    await self.room_admin.create_room(target_room, timeout_sec=self.rpc_timeout_sec)
                target_state_override = None if activate else TakeoverState.SFU_OLD_GENERATION_FENCED.value
                ok_conf, conf_res, conf_err = self.repo.confirm_stream_eviction(
                    tenant_id,
                    carrier,
                    call_sid,
                    owner_id,
                    expected_generation=int(expected_generation),
                    activate=activate,
                    target_state_override=target_state_override,
                )
                if not ok_conf or conf_res is None:
                    raise LiveKitEvictionError(scrub_sensitive_string(str(conf_err or "CONFIRM_DB_REJECTED"))[:120])
                return EvictionResult(
                    confirmed=True,
                    takeover_state=conf_res.takeover_state,
                    evicted_identities=tuple(targets),
                    remaining_identities=(),
                    attempts=attempts_used,
                    requested_at=requested_at,
                    confirmed_at=float(conf_res.eviction_confirmed_at or time.time()),
                    absent_observed_at=absent_ts,
                )

            if last_remaining and not last_err:
                last_err = "PARTICIPANT_STILL_PRESENT"
                self.repo.record_stream_eviction_failure(
                    tenant_id, carrier, call_sid, owner_id, int(expected_generation), last_err
                )

        raise LiveKitEvictionError(
            f"SFU_EVICTION_UNCONFIRMED:{last_err or 'PARTICIPANT_STILL_PRESENT'}"
        )

    async def reconcile_pending_takeover(
        self,
        *,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: int,
        livekit_room: Optional[str] = None,
        activate: bool = True,
    ) -> EvictionResult:
        """Idempotent reconciliation entrypoint for resuming interrupted takeovers."""
        return await self.execute_takeover_eviction(
            tenant_id=tenant_id,
            carrier=carrier,
            call_sid=call_sid,
            owner_id=owner_id,
            expected_generation=expected_generation,
            livekit_room=livekit_room,
            activate=activate,
        )


class LiveKitAdmissionGateway:
    """
    Trusted synchronous admission evaluator (for a signaling admission gateway / reverse proxy)
    that verifies any LiveKit worker/session JWT against durable reservation + edge state before
    permitting signaling upgrade, closing the stock LiveKit raw-JWT reconnection gap even in shared rooms.
    """

    def __init__(self, *, repo: Any, livekit_api_secret: str) -> None:
        self.repo = repo
        self.livekit_api_secret = livekit_api_secret

    def verify_signaling_admission(
        self,
        *,
        raw_jwt: str,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        expected_owner_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        import jwt as pyjwt

        try:
            claims = pyjwt.decode(
                raw_jwt,
                self.livekit_api_secret,
                algorithms=["HS256"],
                options={"require": ["exp", "sub"]},
            )
        except Exception as exc:
            return False, f"JWT_INVALID:{type(exc).__name__}"

        sub = str(claims.get("sub") or "").strip()
        video = claims.get("video") if isinstance(claims.get("video"), dict) else {}
        room_claim = str(video.get("room") or "").strip()
        res = self.repo.get_stream_reservation(tenant_id, carrier, call_sid)
        if res is None:
            return False, "RESERVATION_MISSING"
        owner = expected_owner_id or res.owner_id
        ok_own, gen, err = self.repo.validate_stream_ownership(
            tenant_id,
            carrier,
            call_sid,
            owner,
            expected_generation=int(res.fencing_generation),
            require_eviction_confirmed=True,
        )
        if not ok_own:
            return False, err or "OWNERSHIP_INVALID"
        if sub != str(res.participant_identity or ""):
            return False, f"STALE_OR_MISMATCHED_IDENTITY:expected_g{gen}"
        if room_claim != str(res.livekit_room or ""):
            return False, "STALE_OR_MISMATCHED_ROOM"
        return True, None

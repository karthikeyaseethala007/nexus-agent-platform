"""Scoped MCP Tool Execution Bridge with strict schema validation and acoustic fillers."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import inspect
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.core.security import VoiceSecurityValidator
from src.tools.sample_tools import SAMPLE_TOOL_MANIFESTS, TOOL_HANDLERS


class JSONSchemaValidator:
    """Lightweight zero-dependency JSON Schema validator enforcing strict tool argument contracts."""

    @classmethod
    def validate(cls, schema: Dict[str, Any], data: Any) -> Tuple[bool, List[str]]:
        errors: List[str] = []
        if not isinstance(schema, dict):
            return True, []

        schema_type = schema.get("type")
        if schema_type == "object":
            if not isinstance(data, dict):
                return False, [f"Expected object, got {type(data).__name__}"]

            # 1. Check required fields
            required_fields = schema.get("required", [])
            for req in required_fields:
                if req not in data:
                    errors.append(f"Missing required property: '{req}'")

            # 2. Check additional properties
            properties = schema.get("properties", {})
            allowed_properties = set(properties.keys())
            allow_additional = schema.get("additionalProperties", False)
            if not allow_additional:
                for key in data.keys():
                    if key not in allowed_properties:
                        errors.append(f"Disallowed additional property: '{key}'")

            # 3. Validate individual properties
            for key, val in data.items():
                if key in properties:
                    prop_valid, prop_errors = cls._validate_property(key, properties[key], val)
                    if not prop_valid:
                        errors.extend(prop_errors)

        return (len(errors) == 0), errors

    @classmethod
    def _validate_property(
        cls, prop_name: str, prop_schema: Dict[str, Any], val: Any
    ) -> Tuple[bool, List[str]]:
        errors: List[str] = []
        expected_type = prop_schema.get("type")

        # Type constraints
        if expected_type == "string":
            if not isinstance(val, str):
                return False, [f"Property '{prop_name}' must be a string, got {type(val).__name__}"]
            if "enum" in prop_schema:
                allowed = [str(e).lower() for e in prop_schema["enum"]]
                if val.lower() not in allowed:
                    errors.append(f"Property '{prop_name}' value '{val}' not in allowed enum: {prop_schema['enum']}")
            if "pattern" in prop_schema:
                if not re.search(prop_schema["pattern"], val):
                    errors.append(f"Property '{prop_name}' value '{val}' does not match pattern '{prop_schema['pattern']}'")
            if "minLength" in prop_schema and len(val) < prop_schema["minLength"]:
                errors.append(f"Property '{prop_name}' length ({len(val)}) is less than minLength ({prop_schema['minLength']})")
            if "maxLength" in prop_schema and len(val) > prop_schema["maxLength"]:
                errors.append(f"Property '{prop_name}' length ({len(val)}) exceeds maxLength ({prop_schema['maxLength']})")

        elif expected_type == "number":
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                return False, [f"Property '{prop_name}' must be a number, got {type(val).__name__}"]
            if "minimum" in prop_schema and val < prop_schema["minimum"]:
                errors.append(f"Property '{prop_name}' value {val} is below minimum {prop_schema['minimum']}")
            if "maximum" in prop_schema and val > prop_schema["maximum"]:
                errors.append(f"Property '{prop_name}' value {val} exceeds maximum {prop_schema['maximum']}")

        elif expected_type == "integer":
            if not isinstance(val, int) or isinstance(val, bool):
                return False, [f"Property '{prop_name}' must be an integer, got {type(val).__name__}"]
            if "minimum" in prop_schema and val < prop_schema["minimum"]:
                errors.append(f"Property '{prop_name}' value {val} is below minimum {prop_schema['minimum']}")
            if "maximum" in prop_schema and val > prop_schema["maximum"]:
                errors.append(f"Property '{prop_name}' value {val} exceeds maximum {prop_schema['maximum']}")

        elif expected_type == "boolean":
            if not isinstance(val, bool):
                return False, [f"Property '{prop_name}' must be a boolean, got {type(val).__name__}"]

        elif expected_type == "array":
            if not isinstance(val, list):
                return False, [f"Property '{prop_name}' must be an array, got {type(val).__name__}"]

        return (len(errors) == 0), errors


class MCPDiscoveryCapacityError(TimeoutError):
    """Raised when bounded synchronous MCP discovery capacity is exhausted."""


class TenantScopedMCPRegistry:
    """
    Isolated per-(tenant_id, server_id) MCP tool registry.
    Never launches arbitrary shell commands; discovery and execution use
    explicitly registered manifests/callables or injectable transports with timeouts.

    Synchronous discovery isolation guarantee:
    Python cannot safely forcibly terminate an arbitrary running thread. Timed-out
    or cancelled synchronous discovery callbacks may continue running until they
    return. This registry guarantees:
      1. Bounded outstanding synchronous discovery work (`max_concurrent_sync_discoveries`),
         failing fast with `MCPDiscoveryCapacityError` rather than queuing unboundedly.
      2. Isolation from registry mutation: late callback results after caller timeout
         or cancellation are discarded and never mutate registry state.
    If a hard-stop termination guarantee is required, process isolation is a separate
    future design decision.
    """

    DEFAULT_MAX_CONCURRENT_SYNC_DISCOVERIES = 8

    def __init__(
        self,
        connect_timeout_sec: float = 2.0,
        execution_timeout_sec: float = 10.0,
        max_concurrent_sync_discoveries: int = DEFAULT_MAX_CONCURRENT_SYNC_DISCOVERIES,
    ):
        if max_concurrent_sync_discoveries < 1:
            raise ValueError("max_concurrent_sync_discoveries must be >= 1.")
        self.connect_timeout_sec = connect_timeout_sec
        self.execution_timeout_sec = execution_timeout_sec
        self.max_concurrent_sync_discoveries = max_concurrent_sync_discoveries
        self._servers: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
        self._sync_lock = threading.Lock()
        self._active_sync_discoveries = 0
        self._sync_executor: Optional[ThreadPoolExecutor] = None

    @property
    def active_sync_discoveries(self) -> int:
        with self._sync_lock:
            return self._active_sync_discoveries

    def _release_sync_slot(self) -> None:
        with self._sync_lock:
            if self._active_sync_discoveries > 0:
                self._active_sync_discoveries -= 1

    def _get_sync_executor(self) -> ThreadPoolExecutor:
        with self._sync_lock:
            if self._sync_executor is None:
                self._sync_executor = ThreadPoolExecutor(
                    max_workers=self.max_concurrent_sync_discoveries,
                    thread_name_prefix="mcp-sync-discovery",
                )
            return self._sync_executor

    def close(self) -> None:
        """Shuts down the dedicated synchronous discovery executor without blocking."""
        with self._sync_lock:
            executor = self._sync_executor
            self._sync_executor = None
        if executor is not None:
            executor.shutdown(wait=False)

    async def _run_bounded_sync_discovery(
        self,
        discovery_transport: Callable[[str, str], Any],
        tenant_id: str,
        server_id: str,
    ) -> Any:
        """
        Executes a synchronous discovery callback in a bounded dedicated executor.

        Capacity is acquired before submission and released in the worker thread's
        `finally` block, so caller timeout or coroutine cancellation does NOT
        release capacity while the underlying thread is still running.
        """
        with self._sync_lock:
            if self._active_sync_discoveries >= self.max_concurrent_sync_discoveries:
                raise MCPDiscoveryCapacityError(
                    f"Synchronous MCP discovery capacity exhausted "
                    f"({self.max_concurrent_sync_discoveries} active)."
                )
            self._active_sync_discoveries += 1

        def _run_sync() -> Any:
            try:
                return discovery_transport(tenant_id, server_id)
            finally:
                self._release_sync_slot()

        try:
            executor = self._get_sync_executor()
            future = executor.submit(_run_sync)
        except BaseException:
            self._release_sync_slot()
            raise

        loop = asyncio.get_running_loop()
        return await asyncio.wait_for(
            asyncio.wrap_future(future, loop=loop),
            timeout=self.connect_timeout_sec,
        )

    def register_server_tools(
        self,
        *,
        tenant_id: str,
        server_id: str,
        tools: Dict[str, Dict[str, Any]],
    ) -> None:
        clean_tenant = (tenant_id or "").strip()
        clean_server = (server_id or "").strip()
        if not clean_tenant or not clean_server:
            raise ValueError("tenant_id and server_id must be non-empty.")
        sanitized_tools: Dict[str, Dict[str, Any]] = {}
        for t_name, entry in tools.items():
            clean_tool_name = (t_name or "").strip()
            if not clean_tool_name:
                raise ValueError("tool_name must be non-empty.")
            if isinstance(entry, dict):
                sanitized_tools[clean_tool_name] = {
                    **entry,
                    "server_id": clean_server,
                    "name": clean_tool_name,
                }
            else:
                sanitized_tools[clean_tool_name] = entry
        self._servers[(clean_tenant, clean_server)] = sanitized_tools

    async def discover_tools(
        self,
        *,
        tenant_id: str,
        allowed_tools: Optional[Any],
        server_ids: Optional[Any] = None,
        discovery_transport: Optional[Callable[[str, str], Any]] = None,
    ) -> List[Dict[str, Any]]:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant or allowed_tools is None or len(allowed_tools) == 0:
            return []
        allow_set = set(allowed_tools)
        allowed_servers = set(server_ids) if server_ids is not None else None
        discovered: List[Dict[str, Any]] = []
        server_snapshot = list(self._servers.items())
        for (reg_tenant, reg_server), tool_map in server_snapshot:
            if reg_tenant != clean_tenant:
                continue
            if allowed_servers is not None and reg_server not in allowed_servers:
                continue
            if discovery_transport is not None:
                if inspect.iscoroutinefunction(discovery_transport):
                    res = discovery_transport(reg_tenant, reg_server)
                else:
                    res = await self._run_bounded_sync_discovery(
                        discovery_transport, reg_tenant, reg_server
                    )
                if inspect.isawaitable(res):
                    await asyncio.wait_for(res, timeout=self.connect_timeout_sec)
            # Re-read authoritative registry state in the owning coroutine after transport completion
            current_tool_map = self._servers.get((reg_tenant, reg_server), {})
            for tool_name, entry in current_tool_map.items():
                if tool_name in allow_set:
                    discovered.append({**entry, "server_id": reg_server, "name": tool_name})
        return discovered

    def resolve_tool(
        self,
        *,
        tenant_id: str,
        tool_name: str,
        server_ids: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        clean_tenant = (tenant_id or "").strip()
        allowed_servers = set(server_ids) if server_ids is not None else None
        for (reg_tenant, reg_server), tool_map in self._servers.items():
            if reg_tenant != clean_tenant:
                continue
            if allowed_servers is not None and reg_server not in allowed_servers:
                continue
            if tool_name in tool_map:
                return {**tool_map[tool_name], "server_id": reg_server, "name": tool_name}
        return None


class MCPToolBridge:
    """Manages secure, scoped tool dispatch with schema validation and acoustic fillers."""

    _FORBIDDEN_TENANTS = frozenset({"", "default_tenant", "tenant-default", "unknown"})
    _RESERVED_IDENTITY_KEYS = frozenset({
        "tenant_id",
        "agent_id",
        "user_confirmed",
        "out_of_band_verified",
        "approval_token",
        "requires_human_approval",
        "workflow_id",
        "risk_level",
        "approval_policy_id",
    })

    def __init__(
        self,
        enabled_tools: Optional[list[str]] = None,
        acoustic_filler_threshold_ms: int = 400,
        acoustic_filler_phrase: str = "Looking that up for you right now...",
        strict_mode: bool = False,
        registry: Optional[TenantScopedMCPRegistry] = None,
        execution_timeout_sec: float = 10.0,
    ):
        # Explicit empty list [] must grant ZERO tools (never fall back to all manifests)
        self.enabled_tools = (
            set(SAMPLE_TOOL_MANIFESTS.keys()) if enabled_tools is None else set(enabled_tools)
        )
        self.acoustic_filler_threshold_ms = acoustic_filler_threshold_ms
        self.acoustic_filler_phrase = acoustic_filler_phrase
        self.strict_mode = strict_mode
        self.registry = registry
        self.execution_timeout_sec = execution_timeout_sec

    async def execute_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        tenant_id: str,
        agent_id: str,
        user_confirmed: bool = False,
        out_of_band_verified: bool = False,
        on_acoustic_filler: Optional[Callable[[str], None]] = None,
        server_ids: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Validates tool permissions, enforces strict schema checking, and executes handlers."""
        start_time = time.time()

        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        if not clean_tenant or not clean_agent:
            return {
                "status": "error",
                "error_code": "INVALID_EXECUTION_CONTEXT",
                "message": "Non-empty tenant_id and agent_id are required for tool execution.",
            }
        if self.strict_mode and clean_tenant.lower() in self._FORBIDDEN_TENANTS:
            return {
                "status": "error",
                "error_code": "INVALID_EXECUTION_CONTEXT",
                "message": f"Default or unauthenticated tenant_id '{clean_tenant}' is prohibited in strict_mode.",
            }

        if isinstance(arguments, dict):
            injected = sorted(k for k in arguments.keys() if k in self._RESERVED_IDENTITY_KEYS)
            if injected:
                return {
                    "status": "error",
                    "error_code": "FORBIDDEN_ARGUMENT_OVERRIDE",
                    "message": f"Model arguments cannot override server-side fields: {injected}",
                }

        # 1. Check if tool is allowed for this agent
        if tool_name not in self.enabled_tools:
            return {
                "status": "error",
                "error_code": "TOOL_NOT_ENABLED",
                "message": f"Tool '{tool_name}' is not enabled for agent '{clean_agent}' under tenant '{clean_tenant}'.",
            }

        reg_entry = (
            self.registry.resolve_tool(tenant_id=clean_tenant, tool_name=tool_name, server_ids=server_ids)
            if self.registry is not None
            else None
        )
        if self.registry is not None and reg_entry is None:
            return {
                "status": "error",
                "error_code": "UNKNOWN_TOOL",
                "message": f"Tool '{tool_name}' is not registered for tenant '{clean_tenant}'.",
            }

        manifest = reg_entry.get("manifest", reg_entry) if reg_entry is not None else SAMPLE_TOOL_MANIFESTS.get(tool_name)
        if not manifest:
            return {
                "status": "error",
                "error_code": "UNKNOWN_TOOL",
                "message": f"Tool '{tool_name}' definition not found in capability registry.",
            }

        # 2. Strict JSON Schema Validation BEFORE execution or state change
        input_schema = manifest.get("input_schema")
        if input_schema:
            is_valid, validation_errors = JSONSchemaValidator.validate(input_schema, arguments)
            if not is_valid:
                return {
                    "status": "error",
                    "error_code": "INVALID_TOOL_ARGUMENTS",
                    "message": f"Tool '{tool_name}' argument validation failed: {'; '.join(validation_errors)}",
                    "validation_errors": validation_errors,
                }

        # 3. Validate security authorization gates
        authorized, reason = VoiceSecurityValidator.authorize_tool_execution(
            tool_name=tool_name,
            risk_level=manifest.get("risk_level", "HIGH"),
            requires_out_of_band_auth=manifest.get("requires_out_of_band_auth", False),
            user_confirmed=user_confirmed,
            out_of_band_verified=out_of_band_verified,
        )

        if not authorized:
            return {
                "status": "blocked",
                "error_code": "AUTHORIZATION_REQUIRED",
                "message": reason,
                "risk_level": manifest.get("risk_level", "HIGH"),
            }

        handler = reg_entry.get("handler") if reg_entry is not None else TOOL_HANDLERS.get(tool_name)
        if not handler:
            return {
                "status": "error",
                "error_code": "HANDLER_MISSING",
                "message": f"No executable handler registered for tool '{tool_name}'.",
            }

        # 4. Schedule acoustic filler if tool execution exceeds latency threshold
        filler_task = None
        filler_triggered = False

        async def _trigger_filler_if_slow():
            nonlocal filler_triggered
            await asyncio.sleep(self.acoustic_filler_threshold_ms / 1000.0)
            filler_triggered = True
            if on_acoustic_filler:
                on_acoustic_filler(self.acoustic_filler_phrase)

        filler_task = asyncio.create_task(_trigger_filler_if_slow())

        try:
            # Execute tool safely with explicit execution timeout
            if inspect.iscoroutinefunction(handler):
                result = await asyncio.wait_for(
                    handler(**arguments), timeout=self.execution_timeout_sec
                )
            else:
                result = await asyncio.wait_for(
                    asyncio.to_thread(handler, **arguments),
                    timeout=self.execution_timeout_sec,
                )
        except asyncio.CancelledError:
            # Propagate cancellation explicitly; do not swallow CancelledError or report fake error dict
            raise
        except (asyncio.TimeoutError, TimeoutError):
            return {
                "status": "unknown_reconciliation_required",
                "reconciliation_required": True,
                "error_code": "EXECUTION_TIMEOUT",
                "message": f"Tool '{tool_name}' timed out after {self.execution_timeout_sec}s; reconciliation required.",
            }
        except Exception as e:
            import logging

            logging.getLogger(__name__).warning(
                "MCP tool execution failed: tool=%s tenant=%s error_type=%s",
                tool_name,
                clean_tenant,
                type(e).__name__,
            )
            return {
                "status": "error",
                "error_code": "EXECUTION_EXCEPTION",
                "message": f"Tool '{tool_name}' execution failed ({type(e).__name__}).",
            }
        finally:
            if filler_task and not filler_task.done():
                filler_task.cancel()
                try:
                    await filler_task
                except asyncio.CancelledError:
                    pass

        execution_duration_ms = int((time.time() - start_time) * 1000)
        return {
            "status": "success",
            "tool_name": tool_name,
            "data": result,
            "execution_ms": execution_duration_ms,
            "acoustic_filler_triggered": filler_triggered,
        }

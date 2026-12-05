"""
Stage 3D.14.2: MCP Discovery Execution Isolation and Resource Bounds Tests.

Covers all 10 required offline scenarios using deterministic threading.Event
synchronization:
1. Sync discovery callback blocking beyond timeout.
2. Repeated timeouts do not exceed max_concurrent_sync_discoveries.
3. Capacity is released when the underlying callback actually finishes.
4. Callback finishing after timeout cannot mutate registry state.
5. Late callback result cannot overwrite a newer successful registration.
6. Concurrent discoveries respect the configured capacity.
7. Callback exceptions release capacity exactly once.
8. Coroutine cancellation does not release capacity prematurely.
9. Existing async discovery behavior remains unchanged.
10. Existing metadata-integrity and tenant-isolation behavior remains intact.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Dict

import pytest

from src.tools.mcp_bridge import MCPDiscoveryCapacityError, TenantScopedMCPRegistry


@pytest.mark.asyncio
async def test_sync_discovery_blocks_beyond_timeout_and_releases_on_finish() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=0.05, max_concurrent_sync_discoveries=2)
    registry.register_server_tools(
        tenant_id="tenant-1",
        server_id="srv-1",
        tools={"tool_a": {"description": "A"}},
    )

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocking_transport(tenant_id: str, server_id: str) -> None:
        started.set()
        release.wait(timeout=5.0)
        finished.set()

    try:
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=blocking_transport,
            )

        assert started.is_set()
        # Underlying thread is still running, so capacity MUST still be held
        assert registry.active_sync_discoveries == 1

        release.set()
        assert finished.wait(timeout=2.0)
        # Allow worker thread's finally block to run
        for _ in range(50):
            if registry.active_sync_discoveries == 0:
                break
            await asyncio.sleep(0.01)
        assert registry.active_sync_discoveries == 0
    finally:
        release.set()
        registry.close()


@pytest.mark.asyncio
async def test_repeated_timeouts_respect_capacity_and_fail_deterministically() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=0.03, max_concurrent_sync_discoveries=2)
    registry.register_server_tools(
        tenant_id="tenant-1",
        server_id="srv-1",
        tools={"tool_a": {"description": "A"}},
    )

    release = threading.Event()
    entered_count = 0
    entered_lock = threading.Lock()
    two_entered = threading.Event()

    def hung_transport(tenant_id: str, server_id: str) -> None:
        nonlocal entered_count
        with entered_lock:
            entered_count += 1
            if entered_count == 2:
                two_entered.set()
        release.wait(timeout=5.0)

    try:
        # Timeout #1 and #2 saturate capacity=2
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=hung_transport,
            )
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=hung_transport,
            )

        assert two_entered.wait(timeout=2.0)
        assert registry.active_sync_discoveries == 2

        # Attempt #3 must fail fast with MCPDiscoveryCapacityError without spawning a 3rd callback
        with pytest.raises(MCPDiscoveryCapacityError):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=hung_transport,
            )
        assert entered_count == 2
        assert registry.active_sync_discoveries == 2
    finally:
        release.set()
        for _ in range(50):
            if registry.active_sync_discoveries == 0:
                break
            await asyncio.sleep(0.01)
        registry.close()


@pytest.mark.asyncio
async def test_late_callback_cannot_mutate_or_overwrite_newer_registration() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=0.04, max_concurrent_sync_discoveries=2)
    registry.register_server_tools(
        tenant_id="tenant-1",
        server_id="srv-1",
        tools={"tool_v1": {"description": "v1"}},
    )

    started = threading.Event()
    release = threading.Event()
    late_done = threading.Event()

    def late_returning_transport(tenant_id: str, server_id: str) -> Dict[str, Any]:
        started.set()
        release.wait(timeout=5.0)
        late_done.set()
        # Even if a transport returns stale tool data, registry state must not be overwritten
        return {"tool_v1": {"description": "stale_from_late_callback"}}

    try:
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_v1"],
                discovery_transport=late_returning_transport,
            )
        assert started.is_set()

        # Newer registration arrives after timeout
        registry.register_server_tools(
            tenant_id="tenant-1",
            server_id="srv-1",
            tools={"tool_v2": {"description": "v2_authoritative"}},
        )

        # Unblock late callback
        release.set()
        assert late_done.wait(timeout=2.0)
        await asyncio.sleep(0.02)

        # Newer registration must remain intact and uncorrupted
        assert registry.resolve_tool(tenant_id="tenant-1", tool_name="tool_v1") is None
        resolved_v2 = registry.resolve_tool(tenant_id="tenant-1", tool_name="tool_v2")
        assert resolved_v2 is not None
        assert resolved_v2["description"] == "v2_authoritative"
        assert resolved_v2["server_id"] == "srv-1"
        assert resolved_v2["name"] == "tool_v2"
    finally:
        release.set()
        registry.close()


@pytest.mark.asyncio
async def test_concurrent_discoveries_respect_configured_capacity() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=2.0, max_concurrent_sync_discoveries=2)
    registry.register_server_tools(
        tenant_id="tenant-1",
        server_id="srv-1",
        tools={"tool_a": {"description": "A"}},
    )

    gate = threading.Event()
    two_running = threading.Event()
    current_running = 0
    max_observed = 0
    count_lock = threading.Lock()

    def controlled_transport(tenant_id: str, server_id: str) -> None:
        nonlocal current_running, max_observed
        with count_lock:
            current_running += 1
            if current_running > max_observed:
                max_observed = current_running
            if current_running == 2:
                two_running.set()
        gate.wait(timeout=5.0)
        with count_lock:
            current_running -= 1

    try:
        t1 = asyncio.create_task(
            registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=controlled_transport,
            )
        )
        t2 = asyncio.create_task(
            registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=controlled_transport,
            )
        )

        await asyncio.to_thread(two_running.wait, 2.0)
        assert registry.active_sync_discoveries == 2

        # 3rd concurrent discovery must fail fast with MCPDiscoveryCapacityError
        with pytest.raises(MCPDiscoveryCapacityError):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=controlled_transport,
            )

        gate.set()
        res1, res2 = await asyncio.gather(t1, t2)
        assert len(res1) == 1
        assert len(res2) == 1
        assert max_observed == 2
        assert registry.active_sync_discoveries == 0
    finally:
        gate.set()
        registry.close()


@pytest.mark.asyncio
async def test_sync_callback_exception_releases_capacity_exactly_once() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=1.0, max_concurrent_sync_discoveries=1)
    registry.register_server_tools(
        tenant_id="tenant-1",
        server_id="srv-1",
        tools={"tool_a": {"description": "A"}},
    )

    def failing_transport(tenant_id: str, server_id: str) -> None:
        raise RuntimeError("transport failure")

    try:
        with pytest.raises(RuntimeError, match="transport failure"):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=failing_transport,
            )
        assert registry.active_sync_discoveries == 0

        # Capacity=1 must be usable again immediately after exception
        tools = await registry.discover_tools(
            tenant_id="tenant-1",
            allowed_tools=["tool_a"],
            discovery_transport=lambda t, s: None,
        )
        assert len(tools) == 1
        assert registry.active_sync_discoveries == 0
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_coroutine_cancellation_does_not_release_capacity_prematurely() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=5.0, max_concurrent_sync_discoveries=1)
    registry.register_server_tools(
        tenant_id="tenant-1",
        server_id="srv-1",
        tools={"tool_a": {"description": "A"}},
    )

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_transport(tenant_id: str, server_id: str) -> None:
        started.set()
        release.wait(timeout=5.0)
        finished.set()

    try:
        task = asyncio.create_task(
            registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=slow_transport,
            )
        )
        await asyncio.to_thread(started.wait, 2.0)
        assert registry.active_sync_discoveries == 1

        # Cancel the awaiting coroutine while the sync thread is still running
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Capacity MUST remain occupied until the underlying thread finishes
        assert registry.active_sync_discoveries == 1
        with pytest.raises(MCPDiscoveryCapacityError):
            await registry.discover_tools(
                tenant_id="tenant-1",
                allowed_tools=["tool_a"],
                discovery_transport=lambda t, s: None,
            )

        release.set()
        assert finished.wait(timeout=2.0)
        for _ in range(50):
            if registry.active_sync_discoveries == 0:
                break
            await asyncio.sleep(0.01)
        assert registry.active_sync_discoveries == 0
    finally:
        release.set()
        registry.close()


@pytest.mark.asyncio
async def test_async_discovery_metadata_integrity_and_tenant_isolation_preserved() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=0.5, max_concurrent_sync_discoveries=1)
    registry.register_server_tools(
        tenant_id="tenant-alpha",
        server_id="srv-alpha",
        tools={
            "alpha_tool": {
                "server_id": "spoofed-server",
                "name": "spoofed-name",
                "description": "Alpha",
            }
        },
    )
    registry.register_server_tools(
        tenant_id="tenant-beta",
        server_id="srv-beta",
        tools={"beta_tool": {"description": "Beta"}},
    )

    async def async_transport(tenant_id: str, server_id: str) -> None:
        await asyncio.sleep(0.005)

    try:
        discovered = await registry.discover_tools(
            tenant_id="tenant-alpha",
            allowed_tools=["alpha_tool", "beta_tool"],
            discovery_transport=async_transport,
        )
        assert registry.active_sync_discoveries == 0
        assert len(discovered) == 1
        assert discovered[0]["server_id"] == "srv-alpha"
        assert discovered[0]["name"] == "alpha_tool"
        assert registry.resolve_tool(tenant_id="tenant-alpha", tool_name="beta_tool") is None
    finally:
        registry.close()

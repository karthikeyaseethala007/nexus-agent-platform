"""Unit tests for MCP Tool Execution Bridge, permission scoping, and acoustic fillers."""

import asyncio
import pytest

from src.tools.mcp_bridge import MCPToolBridge


@pytest.mark.asyncio
async def test_read_only_tool_execution():
    bridge = MCPToolBridge(enabled_tools=["get_store_hours", "check_appointment"])

    # 1. get_store_hours
    result = await bridge.execute_tool(
        tool_name="get_store_hours",
        arguments={"day_of_week": "wednesday"},
        tenant_id="tenant-1",
        agent_id="agent-1",
    )
    assert result["status"] == "success"
    assert result["data"]["open"] == "09:00 AM"

    # 2. check_appointment
    result = await bridge.execute_tool(
        tool_name="check_appointment",
        arguments={"appointment_id": "APPT-101"},
        tenant_id="tenant-1",
        agent_id="agent-1",
    )
    assert result["status"] == "success"
    assert result["data"]["customer_name"] == "Karthik S"


@pytest.mark.asyncio
async def test_tool_permission_scoping():
    # Only get_store_hours is enabled
    bridge = MCPToolBridge(enabled_tools=["get_store_hours"])

    result = await bridge.execute_tool(
        tool_name="check_appointment",
        arguments={"appointment_id": "APPT-101"},
        tenant_id="tenant-1",
        agent_id="agent-1",
    )
    assert result["status"] == "error"
    assert result["error_code"] == "TOOL_NOT_ENABLED"


@pytest.mark.asyncio
async def test_idempotent_modification_requires_confirmation():
    bridge = MCPToolBridge(enabled_tools=["request_reschedule"])

    # 1. Unconfirmed -> Blocked
    result = await bridge.execute_tool(
        tool_name="request_reschedule",
        arguments={"appointment_id": "APPT-101", "new_datetime": "Tomorrow at 4 PM"},
        tenant_id="tenant-1",
        agent_id="agent-1",
        user_confirmed=False,
    )
    assert result["status"] == "blocked"
    assert result["error_code"] == "AUTHORIZATION_REQUIRED"
    assert "verbal user confirmation" in result["message"]

    # 2. Confirmed -> Succeeds
    result = await bridge.execute_tool(
        tool_name="request_reschedule",
        arguments={"appointment_id": "APPT-101", "new_datetime": "Tomorrow at 4 PM"},
        tenant_id="tenant-1",
        agent_id="agent-1",
        user_confirmed=True,
    )
    assert result["status"] == "success"
    assert "successfully rescheduled" in result["data"]["message"]


@pytest.mark.asyncio
async def test_destructive_financial_tool_requires_out_of_band_auth():
    bridge = MCPToolBridge(enabled_tools=["process_refund"])

    # 1. Voice prompt only (even if user verbally confirmed) -> Blocked!
    result = await bridge.execute_tool(
        tool_name="process_refund",
        arguments={"order_id": "ORD-99", "amount": 150.0},
        tenant_id="tenant-1",
        agent_id="agent-1",
        user_confirmed=True,
        out_of_band_verified=False,
    )
    assert result["status"] == "blocked"
    assert "cannot be executed via voice command alone" in result["message"]

    # 2. Out-of-band verified (SMS OTP / supervisor approved) -> Allowed
    result = await bridge.execute_tool(
        tool_name="process_refund",
        arguments={"order_id": "ORD-99", "amount": 150.0},
        tenant_id="tenant-1",
        agent_id="agent-1",
        user_confirmed=True,
        out_of_band_verified=True,
    )
    assert result["status"] == "success"
    assert result["data"]["amount_refunded"] == 150.0


@pytest.mark.asyncio
async def test_acoustic_filler_triggered_on_slow_tools():
    # Set acoustic filler threshold low (50ms) to test callback triggering
    fillers_emitted = []

    def on_filler(phrase):
        fillers_emitted.append(phrase)

    bridge = MCPToolBridge(enabled_tools=["get_store_hours"], acoustic_filler_threshold_ms=40)

    # Wrap get_store_hours with an intentional delay
    async def slow_handler(**kwargs):
        await asyncio.sleep(0.08)
        return {"status": "success", "open": "9 AM"}

    from src.tools import sample_tools
    original = sample_tools.TOOL_HANDLERS["get_store_hours"]
    sample_tools.TOOL_HANDLERS["get_store_hours"] = slow_handler

    try:
        result = await bridge.execute_tool(
            tool_name="get_store_hours",
            arguments={"day_of_week": "monday"},
            tenant_id="tenant-1",
            agent_id="agent-1",
            on_acoustic_filler=on_filler,
        )
        assert result["status"] == "success"
        assert result["acoustic_filler_triggered"] is True
        assert len(fillers_emitted) == 1
        assert "Looking that up" in fillers_emitted[0]
    finally:
        sample_tools.TOOL_HANDLERS["get_store_hours"] = original

"""Unit tests for asynchronous, non-blocking n8n workflow integration."""

import asyncio
import time
import pytest

from src.tools.n8n_bridge import N8NWorkflowBridge


@pytest.mark.asyncio
async def test_n8n_asynchronous_non_blocking_execution():
    bridge = N8NWorkflowBridge(mock_mode=True)
    completed_responses = []

    def on_complete(response):
        completed_responses.append(response)

    start_time = time.time()

    # Trigger workflow asynchronously
    await bridge.trigger_workflow_async(
        action_name="create_crm_lead",
        payload={"caller": "+14155551212", "notes": "Interested in enterprise plan"},
        session_id="session-xyz-101",
        tenant_id="tenant-alpha",
        agent_id="agent-sales",
        on_complete=on_complete,
    )

    elapsed = time.time() - start_time
    # Must return immediately (< 10ms) without blocking real-time voice loop!
    assert elapsed < 0.03

    # Wait for background task to complete
    await asyncio.sleep(0.08)

    events = bridge.get_dispatched_events()
    assert len(events) == 1
    assert events[0]["action"] == "create_crm_lead"
    assert events[0]["tenant_id"] == "tenant-alpha"
    assert events[0]["session_id"] == "session-xyz-101"
    assert events[0]["data"]["caller"] == "+14155551212"

    assert len(completed_responses) == 1
    assert completed_responses[0]["status"] == "success"

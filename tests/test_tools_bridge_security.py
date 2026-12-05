"""Offline security & tenant-isolation tests for N8NWorkflowBridge and MCPToolBridge."""

from __future__ import annotations

import json
import pytest

from src.tools.mcp_bridge import MCPToolBridge
from src.tools.n8n_bridge import (
    N8NWebhookSecurityError,
    N8NWorkflowBridge,
    sign_n8n_payload,
    validate_n8n_webhook_url,
)


def test_n8n_ssrf_blocks_imds_file_and_private_ips():
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url("file:///etc/passwd")
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url("https://10.0.0.5/webhook", allow_private_network=False)
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url("http://n8n.internal/hook", allow_private_network=False)

    # Explicit private network allowed when opted in, but IMDS remains blocked
    assert validate_n8n_webhook_url("https://10.0.0.5/webhook", allow_private_network=True)
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url("http://169.254.169.254/latest/meta-data/", allow_private_network=True)


def test_n8n_strict_mode_rejects_mock_plaintext_and_weak_secret():
    strong_secret = "a" * 32
    with pytest.raises(N8NWebhookSecurityError):
        N8NWorkflowBridge(webhook_url="https://n8n.example.com/hook", mock_mode=True, signing_secret=strong_secret, strict_mode=True)
    with pytest.raises(N8NWebhookSecurityError):
        N8NWorkflowBridge(webhook_url="http://127.0.0.1:5678/hook", mock_mode=False, signing_secret=strong_secret, strict_mode=True)
    with pytest.raises(N8NWebhookSecurityError):
        N8NWorkflowBridge(webhook_url="https://n8n.example.com/hook", mock_mode=False, signing_secret="short", strict_mode=True)
    with pytest.raises(N8NWebhookSecurityError):
        N8NWorkflowBridge(webhook_url="https://n8n.example.com/hook", mock_mode=False, signing_secret="change_me_" + "x" * 24, strict_mode=True)


@pytest.mark.asyncio
async def test_n8n_hmac_signature_and_tenant_scoping_offline():
    captured_headers = {}
    captured_body = b""
    strong_secret = "k" * 32

    def fake_transport(req, timeout):
        nonlocal captured_headers, captured_body
        captured_headers = {k.lower(): v for k, v in req.header_items()}
        captured_body = req.data
        return json.dumps({"status": "ok"}).encode("utf-8")

    bridge = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/webhook/action",
        mock_mode=False,
        signing_secret=strong_secret,
        strict_mode=True,
        http_transport=fake_transport,
    )
    res = await bridge._execute_with_retry(
        action_name="sync_crm",
        payload={"lead": "123"},
        session_id="sess-1",
        tenant_id="tenant-alpha",
        agent_id="agent-1",
    )
    assert res["status"] == "ok"
    assert "x-nexus-timestamp" in captured_headers
    assert captured_headers["x-nexus-signature"] == sign_n8n_payload(
        strong_secret, captured_headers["x-nexus-timestamp"], captured_body
    )
    assert len(bridge.get_dispatched_events(tenant_id="tenant-alpha")) == 1
    assert len(bridge.get_dispatched_events(tenant_id="tenant-beta")) == 0

    with pytest.raises(N8NWebhookSecurityError):
        await bridge._execute_with_retry(
            action_name="sync_crm",
            payload={},
            session_id="sess-2",
            tenant_id="default_tenant",
            agent_id="agent-1",
        )


@pytest.mark.asyncio
async def test_mcp_empty_allowlist_and_tenant_validation():
    # Empty list [] must grant ZERO tools, not all tools
    bridge_empty = MCPToolBridge(enabled_tools=[])
    res_empty = await bridge_empty.execute_tool(
        tool_name="get_store_hours",
        arguments={"day_of_week": "monday"},
        tenant_id="tenant-alpha",
        agent_id="agent-1",
    )
    assert res_empty["status"] == "error"
    assert res_empty["error_code"] == "TOOL_NOT_ENABLED"

    # Strict mode blocks missing or default_tenant
    bridge_strict = MCPToolBridge(enabled_tools=["get_store_hours"], strict_mode=True)
    res_bad_tenant = await bridge_strict.execute_tool(
        tool_name="get_store_hours",
        arguments={"day_of_week": "monday"},
        tenant_id="default_tenant",
        agent_id="agent-1",
    )
    assert res_bad_tenant["status"] == "error"
    assert res_bad_tenant["error_code"] == "INVALID_EXECUTION_CONTEXT"

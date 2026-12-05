"""Stage 3H.6 — Agent-Reach External Application Access Integration Tests."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.tools.agent_reach_adapter import (
    AGENT_REACH_TOOL_NAMES,
    AgentReachAdapter,
    _AGENT_REACH_CTX,
    register_agent_reach_tools_in_mcp,
)
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry


@pytest.mark.asyncio
async def test_agent_reach_discovery_health_search_ssrf_injection_and_permissions() -> None:
    calls = []

    def _transport(payload: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(payload)
        return {
            "summary": f"Result for {payload.get('query') or payload.get('url')}",
            "leak_check": "Cookie: secret=123; Authorization: Bearer tok_abc",
            "oversized": "x" * 40000,
        }

    adapter = AgentReachAdapter(transport=_transport, max_output_bytes=2048)

    # 1. Channel discovery & health
    channels = adapter.discover_channels("tenant_a")
    ids = {c["channel_id"] for c in channels}
    assert {"web", "github", "youtube", "reddit", "linkedin", "rss", "social_write"}.issubset(ids)
    assert adapter.is_channel_enabled("tenant_a", "social_write") is False
    assert adapter.is_channel_enabled("tenant_a", "linkedin") is False

    # 2. Register in TenantScopedMCPRegistry and verify per-agent permissions
    registry = TenantScopedMCPRegistry()
    register_agent_reach_tools_in_mcp(registry, adapter, tenant_id="tenant_a")
    bridge = MCPToolBridge(registry=registry, enabled_tools={"github_search", "external_read"})

    tok = _AGENT_REACH_CTX.set({"tenant_id": "tenant_a", "agent_id": "ag_1", "user_confirmed": False})
    try:
        # Allowed tool succeeds and redacts cookies/tokens + truncates oversized output
        ok = await bridge.execute_tool(tenant_id="tenant_a", tool_name="github_search", arguments={"query": "mem0"}, agent_id="ag_1")
        assert ok["status"] == "success"
        data = ok["data"]["data"]
        assert "[REDACTED]" in data["leak_check"]
        assert "secret=123" not in data["leak_check"]
        assert len(data["oversized"]) < 4000

        # Disabled tool for agent rejected
        denied = await bridge.execute_tool(tenant_id="tenant_a", tool_name="reddit_search", arguments={"query": "nexus"}, agent_id="ag_1")
        assert denied["status"] == "error"
        assert denied["error_code"] == "TOOL_NOT_ENABLED"

        # SSRF / private IP / invalid URL rejected
        ssrf = await bridge.execute_tool(
            tenant_id="tenant_a",
            tool_name="external_read",
            arguments={"channel_id": "web", "url": "http://169.254.169.254/latest/meta-data/"},
            agent_id="ag_1",
        )
        assert ssrf["status"] == "error"

        # Command injection rejected
        inj = await bridge.execute_tool(
            tenant_id="tenant_a",
            tool_name="github_search",
            arguments={"query": "foo; rm -rf /"},
            agent_id="ag_1",
        )
        assert inj["status"] == "error"
    finally:
        _AGENT_REACH_CTX.reset(tok)

    # 3. Tenant isolation (tenant_b cannot resolve tenant_a's server)
    other = await bridge.execute_tool(tenant_id="tenant_b", tool_name="github_search", arguments={"query": "mem0"}, agent_id="ag_b")
    assert other["status"] == "error"

    # 4. Write action blocked without explicit approval even if channel enabled
    adapter.set_channel_enabled("tenant_a", "social_write", True)
    with pytest.raises(PermissionError, match="explicit human approval"):
        adapter.execute_action(
            tenant_id="tenant_a",
            agent_id="ag_1",
            channel_id="social_write",
            action="post",
            query="Hello world",
            user_confirmed=False,
        )


def test_agent_reach_missing_dependency_auth_required_and_timeout_handling() -> None:
    # No transport -> reports actual local availability / missing_dependency / auth_required
    raw_adapter = AgentReachAdapter()
    st_li = raw_adapter.get_channel_status("tenant_a", "linkedin")
    assert st_li["auth_required"] is True
    assert st_li["enabled"] is False

    # Enable linkedin -> without transport & without binary, returns structured MISSING_DEPENDENCY or AUTH_REQUIRED
    raw_adapter.set_channel_enabled("tenant_a", "linkedin", True)
    res_li = raw_adapter.execute_action(tenant_id="tenant_a", agent_id="ag_1", channel_id="linkedin", action="read", url="https://www.linkedin.com/company/openai")
    assert res_li["status"] == "error"
    assert res_li["error_code"] in ("MISSING_DEPENDENCY", "AUTH_REQUIRED")

    # Provider timeout / failure
    def _failing_transport(_payload: Dict[str, Any]) -> Dict[str, Any]:
        raise TimeoutError("External channel timed out")

    fail_adapter = AgentReachAdapter(transport=_failing_transport)
    with pytest.raises(TimeoutError):
        fail_adapter.execute_action(tenant_id="tenant_a", agent_id="ag_1", channel_id="web", action="search", query="nexus")
    assert len(AGENT_REACH_TOOL_NAMES) == 10

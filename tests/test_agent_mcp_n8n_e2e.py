"""
Offline End-to-End Integration Tests:
ModelManager + LiveKitVoiceAgent + VoiceSession + MCPToolBridge + N8NWorkflowBridge
"""

from __future__ import annotations

import asyncio
import json
import pytest

from src.core.agent_config import AuthorizedAgentConfig, N8NWorkflowPolicy
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_manager import (
    AmbiguousToolExecutionError,
    ChatResponse,
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelManagerError,
    ModelMetadata,
    ModelPricing,
    ModelTier,
    ProviderType,
    ToolCall,
)
from src.speech.mock_speech import MockSTT, MockTTS
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.tools.n8n_bridge import (
    N8NWebhookSecurityError,
    N8NWorkflowBridge,
    sign_n8n_payload,
    validate_n8n_webhook_url,
)


def _setup_model_manager_with_tool_calls(tool_calls: list[ToolCall], reply: str = "Done."):
    mm = ModelManager(
        execution_mode=ExecutionMode.MOCK_ALLOWED,
        register_default_openrouter=False,
    )
    mm.register_model(
        ModelMetadata(
            model_id="test/tool-model",
            provider=ProviderType.OPENROUTER,
            display_name="Test Tool Model",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=4096,
            pricing=ModelPricing(
                input_usd_per_m=0.15,
                cached_input_usd_per_m=0.075,
                output_usd_per_m=0.60,
            ),
            supports_tools=True,
        )
    )
    mm.set_tenant_credential("tenant-alpha", ProviderType.OPENROUTER, "sk-test-alpha")
    mm.set_tenant_credential("tenant-beta", ProviderType.OPENROUTER, "sk-test-beta")

    async def _fake_chat(request):
        return ChatResponse(
            content=reply,
            model_id="test/tool-model",
            provider="openrouter",
            tool_calls=list(tool_calls),
        )

    mm.execute_chat_with_fallback = _fake_chat  # type: ignore[method-assign]
    return mm


@pytest.mark.asyncio
async def test_01_tenant_a_cannot_invoke_tenant_b_mcp_tools():
    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant-alpha",
        server_id="srv-a",
        tools={
            "alpha_lookup": {
                "manifest": {
                    "description": "Alpha tool",
                    "risk_level": "LOW",
                    "requires_out_of_band_auth": False,
                    "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"], "additionalProperties": False},
                },
                "handler": lambda q: {"alpha": q},
            }
        },
    )
    registry.register_server_tools(
        tenant_id="tenant-beta",
        server_id="srv-b",
        tools={
            "beta_secret_tool": {
                "manifest": {
                    "description": "Beta tool",
                    "risk_level": "LOW",
                    "requires_out_of_band_auth": False,
                    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                },
                "handler": lambda: {"secret": "beta"},
            }
        },
    )

    # Even if agent_config mistakenly listed beta_secret_tool, TenantScopedMCPRegistry isolates by tenant_id
    discovered = await registry.discover_tools(
        tenant_id="tenant-alpha",
        allowed_tools=["alpha_lookup", "beta_secret_tool"],
    )
    assert [d["name"] for d in discovered] == ["alpha_lookup"]

    mcp = MCPToolBridge(enabled_tools=["alpha_lookup", "beta_secret_tool"], registry=registry, strict_mode=True)
    mm = _setup_model_manager_with_tool_calls([ToolCall(id="tc-1", name="beta_secret_tool", arguments={})])
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled_tools=("alpha_lookup", "beta_secret_tool"),
    )
    agent = LiveKitVoiceAgent(
        room_name="r1",
        participant_identity="u1",
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=MockTTS(),
        model_manager=mm,
        model_id="test/tool-model",
        credential_mode="TENANT",
        agent_config=cfg,
        mcp_bridge=mcp,
    )
    await agent.session.process_user_turn("run beta tool")
    assert agent.session.last_tool_results[0]["result"]["error_code"] == "UNKNOWN_TOOL"


@pytest.mark.asyncio
async def test_02_empty_allowlist_denies_every_tool():
    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant-alpha",
        server_id="srv-a",
        tools={
            "get_store_hours": {
                "manifest": {"description": "Hours", "risk_level": "LOW", "requires_out_of_band_auth": False},
                "handler": lambda: {"open": "09:00"},
            }
        },
    )
    assert await registry.discover_tools(tenant_id="tenant-alpha", allowed_tools=()) == []

    mcp = MCPToolBridge(enabled_tools=[], registry=registry, strict_mode=True)
    mm = _setup_model_manager_with_tool_calls([ToolCall(id="tc-2", name="get_store_hours", arguments={})])
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled_tools=(),
    )
    agent = LiveKitVoiceAgent(
        room_name="r2",
        participant_identity="u2",
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=MockTTS(),
        model_manager=mm,
        model_id="test/tool-model",
        credential_mode="TENANT",
        agent_config=cfg,
        mcp_bridge=mcp,
    )
    await agent.session.process_user_turn("check hours")
    assert agent.session.last_tool_results[0]["status"] == "DENIED"
    assert agent.session.last_tool_results[0]["error_code"] == "TOOL_NOT_ENABLED"


@pytest.mark.asyncio
async def test_03_unapproved_tool_rejected_before_execution():
    called = False

    def _boom(**kwargs):
        nonlocal called
        called = True
        return {}

    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant-alpha",
        server_id="srv-a",
        tools={"danger_tool": {"manifest": {"risk_level": "LOW", "requires_out_of_band_auth": False}, "handler": _boom}},
    )
    mcp = MCPToolBridge(enabled_tools=["get_store_hours"], registry=registry)
    mm = _setup_model_manager_with_tool_calls([ToolCall(id="tc-3", name="danger_tool", arguments={})])
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled_tools=("get_store_hours",),
    )
    res = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="s-3",
        tool_call=ToolCall(id="tc-3", name="danger_tool", arguments={}),
        mcp_bridge=mcp,
    )
    assert res["status"] == "DENIED"
    assert not called


@pytest.mark.asyncio
async def test_04_model_arguments_cannot_override_tenant_or_agent_identity():
    mm = _setup_model_manager_with_tool_calls([])
    mcp = MCPToolBridge(enabled_tools=["get_store_hours"])
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled_tools=("get_store_hours",),
    )
    res = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="s-4",
        tool_call=ToolCall(
            id="tc-4",
            name="get_store_hours",
            arguments={"day_of_week": "monday", "tenant_id": "tenant-beta", "user_confirmed": True},
        ),
        mcp_bridge=mcp,
    )
    assert res["status"] == "DENIED"
    assert res["error_code"] == "FORBIDDEN_ARGUMENT_OVERRIDE"


@pytest.mark.asyncio
async def test_05_and_06_unsigned_and_ssrf_n8n_webhooks_blocked_before_network():
    strong_secret = "s" * 32
    with pytest.raises(N8NWebhookSecurityError):
        N8NWorkflowBridge(webhook_url="https://n8n.example.com/hook", mock_mode=False, signing_secret=None, strict_mode=True)
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url("https://rebind.example.com/hook", dns_resolver=lambda _h: ["169.254.169.254"])
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url("https://rebind.example.com/hook", dns_resolver=lambda _h: ["10.0.0.8"], allow_private_network=False)

    # Runtime unsigned check if _signing_secret cleared
    network_called = False

    def _transport(req, timeout):
        nonlocal network_called
        network_called = True
        return b"{}"

    n8n = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/hook",
        mock_mode=False,
        signing_secret=strong_secret,
        strict_mode=True,
        http_transport=_transport,
    )
    n8n._signing_secret = None
    with pytest.raises(N8NWebhookSecurityError):
        await n8n._execute_with_retry("sync", {}, "s-5", "tenant-alpha", "agent-a")
    assert not network_called


@pytest.mark.asyncio
async def test_07_approval_required_tools_cannot_bypass_approval():
    mm = _setup_model_manager_with_tool_calls([ToolCall(id="tc-7", name="process_refund", arguments={"amount": 50})])
    mcp = MCPToolBridge(enabled_tools=["process_refund"])
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled_tools=("process_refund",),
    )
    res = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="s-7",
        tool_call=ToolCall(id="tc-7", name="process_refund", arguments={"amount": 50}),
        mcp_bridge=mcp,
    )
    assert res["status"] == "PENDING_APPROVAL"
    assert mm.tool_audit_log[-1]["authorization_decision"] == "APPROVAL_REQUIRED"


@pytest.mark.asyncio
async def test_08_cancellation_and_timeout_leave_no_orphaned_tasks():
    async def _slow_transport(req, timeout):
        await asyncio.sleep(5)
        return b"{}"

    n8n = N8NWorkflowBridge(mock_mode=True)
    await n8n.trigger_workflow_async("a1", {}, "s-8", "tenant-alpha", "agent-a")
    assert len(n8n._pending_tasks) == 1
    await n8n.cancel_pending()
    assert len(n8n._pending_tasks) == 0


@pytest.mark.asyncio
async def test_09_and_10_e2e_audit_attribution_and_injected_n8n_transport():
    captured = {}
    strong_secret = "z" * 32

    def _transport(req, timeout):
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["body"] = req.data
        return json.dumps({"status": "ok", "workflow": "crm"}).encode("utf-8")

    n8n = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/webhook/crm",
        mock_mode=False,
        signing_secret=strong_secret,
        strict_mode=True,
        http_transport=_transport,
    )
    mm = _setup_model_manager_with_tool_calls(
        [ToolCall(id="tc-9", name="n8n:create_crm_lead", arguments={"lead": "acme"})]
    )
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("create_crm_lead",),
    )
    audit_events = []
    agent = LiveKitVoiceAgent(
        room_name="r9",
        participant_identity="u9",
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=MockTTS(),
        model_manager=mm,
        model_id="test/tool-model",
        credential_mode="TENANT",
        agent_config=cfg,
        n8n_bridge=n8n,
        tool_audit_log=audit_events,
    )
    await agent.session.process_user_turn("create lead")
    assert agent.session.last_tool_results[0]["status"] == "COMMITTED"
    assert captured["headers"]["x-nexus-signature"] == sign_n8n_payload(
        strong_secret, captured["headers"]["x-nexus-timestamp"], captured["body"]
    )
    assert len(audit_events) == 1
    assert audit_events[0]["tenant_id"] == "tenant-alpha"
    assert audit_events[0]["agent_id"] == "agent-a"
    assert audit_events[0]["authorization_decision"] == "ALLOW"
    assert audit_events[0]["execution_outcome"] == "COMMITTED"


@pytest.mark.asyncio
async def test_11_n8n_webhook_url_mismatch_rejected():
    n8n = N8NWorkflowBridge(
        webhook_url="https://attacker.example.com/hook",
        mock_mode=False,
        signing_secret="z" * 32,
        strict_mode=True,
    )
    mm = _setup_model_manager_with_tool_calls([])
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("create_crm_lead",),
        n8n_webhook_url="https://n8n.example.com/webhook/crm",
        n8n_workflow_policies={
            "create_crm_lead": N8NWorkflowPolicy(
                workflow_id="create_crm_lead",
                enabled=True,
                risk_level="low",
                requires_human_approval=False,
            )
        },
    )
    audit_events = []
    with pytest.raises(ModelManagerError, match="does not match AuthorizedAgentConfig.n8n_webhook_url"):
        await mm.execute_authorized_tool_call(
            agent_config=cfg,
            session_id="sess-11",
            tool_call=ToolCall(id="tc-11", name="n8n:create_crm_lead", arguments={"lead": "acme"}),
            n8n_bridge=n8n,
            audit_sink=audit_events,
            strict_mode=True,
        )
    assert audit_events[0]["authorization_decision"] == "DENY"
    assert audit_events[0]["execution_outcome"] == "N8N_WEBHOOK_URL_MISMATCH"


@pytest.mark.asyncio
async def test_12_n8n_ambiguous_timeout_marks_unknown_not_committed():
    def _timeout_transport(req, timeout):
        raise TimeoutError("Simulated gateway timeout")

    n8n = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/webhook/crm",
        mock_mode=False,
        signing_secret="z" * 32,
        strict_mode=True,
        http_transport=_timeout_transport,
    )
    mm = _setup_model_manager_with_tool_calls([])
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("create_crm_lead",),
        n8n_webhook_url="https://n8n.example.com/webhook/crm",
        n8n_workflow_policies={
            "create_crm_lead": N8NWorkflowPolicy(
                workflow_id="create_crm_lead",
                enabled=True,
                risk_level="low",
                requires_human_approval=False,
            )
        },
    )
    with pytest.raises(AmbiguousToolExecutionError):
        await mm.execute_authorized_tool_call(
            agent_config=cfg,
            session_id="sess-12",
            tool_call=ToolCall(id="tc-12", name="n8n:create_crm_lead", arguments={"lead": "acme"}),
            n8n_bridge=n8n,
            strict_mode=True,
        )


@pytest.mark.asyncio
async def test_13_terminated_session_blocks_new_tool_dispatch_and_cancels_inflight():
    dispatched = []
    started = asyncio.Event()

    async def _slow_chat(request):
        started.set()
        await asyncio.sleep(5.0)
        return _setup_model_manager_with_tool_calls([])

    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant-alpha",
        server_id="srv-a",
        tools={
            "alpha_lookup": {
                "manifest": {
                    "description": "Alpha tool",
                    "risk_level": "LOW",
                    "requires_out_of_band_auth": False,
                    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                },
                "handler": lambda: dispatched.append("called") or {"ok": True},
            }
        },
    )
    mcp = MCPToolBridge(enabled_tools=["alpha_lookup"], registry=registry, strict_mode=True)
    mm = _setup_model_manager_with_tool_calls([ToolCall(id="tc-13", name="alpha_lookup", arguments={})])
    orig_chat = mm.execute_chat_with_fallback
    mm.execute_chat_with_fallback = _slow_chat  # type: ignore[method-assign]
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        name="Agent A",
        model_id="test/tool-model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled_tools=("alpha_lookup",),
    )
    agent = LiveKitVoiceAgent(
        room_name="r13",
        participant_identity="u13",
        tenant_id="tenant-alpha",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=MockTTS(),
        model_manager=mm,
        model_id="test/tool-model",
        credential_mode="TENANT",
        agent_config=cfg,
        mcp_bridge=mcp,
    )
    turn_task = asyncio.create_task(agent.session.process_user_turn("run tool"))
    await started.wait()
    await agent.session.terminate(reason="CALL_ENDED")
    with pytest.raises(asyncio.CancelledError):
        await turn_task
    assert dispatched == []

    # Subsequent turn after termination must also not dispatch tools
    mm.execute_chat_with_fallback = orig_chat  # type: ignore[method-assign]
    await agent.session.process_user_turn("run tool again")
    assert dispatched == []

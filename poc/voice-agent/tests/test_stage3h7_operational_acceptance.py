"""Stage 3H.7 — Accelerated Integration Acceptance & Subprocess/SDK Contract Tests."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import jwt
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.agent_workspace import AgentMemoryStore
from src.core.auth import PrincipalAuthenticator
from src.core.conversational_execution import ConversationalExecutionEngine, PlanStatus, StepType
from src.core.mem0_adapter import Mem0Adapter
from src.tools.agent_reach_adapter import AgentReachAdapter
from src.web.server import ControlPlaneDependencies, create_control_plane_app
from tests.test_stage3h4_real_agent_execution import (
    _RealRuntimeRepo,
    _StubExternalLLMAdapter,
    _build_real_model_manager,
)


def _write_test_cli(tmp_path: Path, name: str, body: str) -> str:
    p = tmp_path / name
    p.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_agent_reach_real_subprocess_timeout_malformed_and_clean_env(tmp_path: Path) -> None:
    # 1. Valid controlled executable returns JSON and receives minimal clean env (no secrets)
    ok_cli = _write_test_cli(
        tmp_path,
        "fake_agent_reach_ok.py",
        """
import json, os, sys
print(json.dumps({"argv": sys.argv[1:], "has_home": "HOME" in os.environ, "cookie": "Cookie: abc=123"}))
""",
    )
    adapter = AgentReachAdapter(executable_overrides={"agent-reach": ok_cli}, timeout_seconds=5.0)
    res = adapter.execute_action(tenant_id="tenant_a", agent_id="ag_1", channel_id="web", action="search", query="nexus")
    assert res["status"] == "success"
    assert res["backend"] == "agent-reach"
    assert res["data"]["argv"] == ["web", "search", "nexus"]
    assert res["data"]["has_home"] is False
    assert "[REDACTED]" in res["data"]["cookie"]

    # 2. TimeoutExpired -> structured TIMEOUT error
    slow_cli = _write_test_cli(tmp_path, "fake_agent_reach_slow.py", "import time; time.sleep(2.0)")
    slow_adapter = AgentReachAdapter(executable_overrides={"agent-reach": slow_cli}, timeout_seconds=0.2)
    t_res = slow_adapter.execute_action(tenant_id="tenant_a", agent_id="ag_1", channel_id="web", action="search", query="slow")
    assert t_res["status"] == "error" and t_res["error_code"] == "TIMEOUT"

    # 3. Malformed JSON stdout -> MALFORMED_OUTPUT
    bad_cli = _write_test_cli(tmp_path, "fake_agent_reach_bad.py", "print('not-json-{{{')")
    bad_adapter = AgentReachAdapter(executable_overrides={"agent-reach": bad_cli})
    b_res = bad_adapter.execute_action(tenant_id="tenant_a", agent_id="ag_1", channel_id="web", action="search", query="bad")
    assert b_res["status"] == "error" and b_res["error_code"] == "MALFORMED_OUTPUT"

    # 4. Missing executable -> MISSING_DEPENDENCY
    miss_adapter = AgentReachAdapter(executable_overrides={"agent-reach": str(tmp_path / "does_not_exist")})
    m_res = miss_adapter.execute_action(tenant_id="tenant_a", agent_id="ag_1", channel_id="web", action="search", query="miss")
    assert m_res["status"] == "error" and m_res["error_code"] == "MISSING_DEPENDENCY"


@pytest.mark.asyncio
async def test_mem0_sdk_contract_no_duplicate_on_retry_and_dashboard_health() -> None:
    # Compatible Mem0 SDK client simulating mem0ai.Memory return shapes
    class _FakeMem0SDK:
        def __init__(self) -> None:
            self.items: Dict[str, Dict[str, Any]] = {}

        def add(self, data: str, **kwargs: Any) -> Dict[str, Any]:
            mid = f"sdk_{len(self.items) + 1}"
            self.items[mid] = {"id": mid, "memory": data, "metadata": kwargs.get("metadata") or {}}
            return {"results": [{"id": mid, "memory": data, "event": "ADD"}]}

        def search(self, query: str, **kwargs: Any) -> Dict[str, Any]:
            return {"results": [v for v in self.items.values() if query.lower().split()[0] in v["memory"].lower()]}

        def get(self, memory_id: str) -> Any:
            return self.items.get(memory_id)

        def update(self, memory_id: str, data: str) -> Dict[str, Any]:
            self.items[memory_id]["memory"] = data
            return {"message": "Memory updated successfully"}

        def delete(self, memory_id: str) -> Dict[str, Any]:
            self.items.pop(memory_id, None)
            return {"message": "Memory deleted successfully"}

        def get_all(self, **kwargs: Any) -> Dict[str, Any]:
            return {"results": list(self.items.values())}

    sdk = _FakeMem0SDK()
    mem0_sdk = Mem0Adapter(mem0_client=sdk)
    assert mem0_sdk.get_memory_health()["provider"] == "mem0_sdk"

    added = mem0_sdk.add_memory(tenant_id="tenant_a", scope="user", user_id="u_1", content="Prefer concise TypeScript")
    assert added["status"] == "stored" and added["memory_id"] == "sdk_1"
    assert len(mem0_sdk.search_memory(tenant_id="tenant_a", query="TypeScript", scopes=("user",), user_id="u_1")) == 1
    assert mem0_sdk.update_memory(tenant_id="tenant_a", scope="user", memory_id="sdk_1", user_id="u_1", content="Prefer Go") is not None
    assert mem0_sdk.delete_memory(tenant_id="tenant_b", scope="user", memory_id="sdk_1", user_id="u_1") is False
    assert mem0_sdk.delete_memory(tenant_id="tenant_a", scope="user", memory_id="sdk_1", user_id="u_1") is True

    # Verify no duplicate memory writes on plan retry (AgentMemoryStore fallback)
    repo = _RealRuntimeRepo()
    repo.put_agent("tenant_a", "ag_1", model_id="openrouter/gpt-4o-mini")
    repo.put_agent("tenant_a", "scope_user")
    mem_store = AgentMemoryStore(model_repo=repo)
    mem0 = Mem0Adapter(memory_store=mem_store)
    adapter = _StubExternalLLMAdapter()
    mm = _build_real_model_manager(repo, adapter)
    eng = ConversationalExecutionEngine(model_repo=repo, model_manager=mm, memory_store=mem_store, mem0_adapter=mem0)

    # Step 1 writes preference & succeeds, Step 2 fails deterministically on attempt 1
    p = await eng.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="ag_1",
        session_id="sess_retry_mem",
        user_message="Retry without duplicate memory",
        explicit_steps=[
            {"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Remember that I prefer Python", "user_id": "u_1"}},
            {"step_id": "s2", "step_type": StepType.MCP_TOOL.value, "depends_on": ["s1"], "params": {"tool_name": "missing_tool"}},
        ],
    )
    pid = p["plan"]["plan_id"]
    failed = await eng.execute_plan(tenant_id="tenant_a", plan_id=pid)
    assert failed.status == PlanStatus.FAILED.value
    assert len(mem0.list_memories(tenant_id="tenant_a", scope="user", user_id="u_1")) == 1

    # Retrying plan does NOT re-execute s1 or duplicate the memory
    await eng.execute_plan(tenant_id="tenant_a", plan_id=pid)
    assert len(mem0.list_memories(tenant_id="tenant_a", scope="user", user_id="u_1")) == 1

    # Dashboard HTTP endpoints expose truthful channel summary & Mem0 health
    secret = "stage3h7-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    now = int(time.time())
    tok = jwt.encode(
        {"sub": "u_1", "tenant_id": "tenant_a", "permissions": ["agent:read", "agent:write"], "iat": now, "exp": now + 300, "jti": str(uuid.uuid4()), "iss": "nexus-test", "aud": "nexus-api"},
        secret,
        algorithm="HS256",
    )
    app = create_control_plane_app(deps=ControlPlaneDependencies(model_repo=repo, model_manager=mm, authenticator=auth, strict_mode=False))
    client = TestClient(app)
    ext = client.get("/api/v1/external/channels", headers={"Authorization": f"Bearer {tok}"})
    assert ext.status_code == 200
    assert "summary" in ext.json() and ext.json()["summary"]["total"] >= 6
    mem_h = client.get("/api/v1/memory/health", headers={"Authorization": f"Bearer {tok}"})
    assert mem_h.status_code == 200
    assert mem_h.json()["provider"] == "nexus_agent_memory_store"

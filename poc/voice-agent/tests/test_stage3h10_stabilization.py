"""Stage 3H.10 — Integration Stabilization Tests (YouTube NDJSON, GitHub Auth, Web/Reddit Doctor, Mem0 Health)."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.agent_workspace import AgentMemoryStore
from src.core.mem0_adapter import Mem0Adapter
from src.tools.agent_reach_adapter import AgentReachAdapter
from tests.test_stage3h4_real_agent_execution import _RealRuntimeRepo


def _write_cli(tmp_path: Path, name: str, body: str) -> str:
    p = tmp_path / name
    p.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_youtube_ndjson_zero_one_multi_and_malformed(tmp_path: Path) -> None:
    # 0 results (empty stdout)
    cli_zero = _write_cli(tmp_path, "yt_zero.py", "print('')")
    ad0 = AgentReachAdapter(executable_overrides={"yt-dlp": cli_zero})
    r0 = ad0.execute_action(tenant_id="t1", agent_id="ag1", channel_id="youtube", action="search", query="empty")
    assert r0["status"] == "success"
    assert r0["data"] == {"results": [], "count": 0}

    # 1 result (single JSON object)
    cli_one = _write_cli(
        tmp_path,
        "yt_one.py",
        'import json; print(json.dumps({"id": "dQw4w9WgXcQ", "title": "Single", "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "duration": 212}))',
    )
    ad1 = AgentReachAdapter(executable_overrides={"yt-dlp": cli_one})
    r1 = ad1.execute_action(tenant_id="t1", agent_id="ag1", channel_id="youtube", action="search", query="single")
    assert r1["status"] == "success"
    assert r1["data"]["count"] == 1
    assert r1["data"]["results"][0]["id"] == "dQw4w9WgXcQ"

    # Multiple results (NDJSON) + invalid ID/SSRF URL filtered out
    cli_multi = _write_cli(
        tmp_path,
        "yt_multi.py",
        """
import json
lines = [
    {"id": "vid_000001", "title": "First", "webpage_url": "https://www.youtube.com/watch?v=vid_000001", "duration": 60},
    {"id": "vid_000002", "title": "Second", "webpage_url": "https://www.youtube.com/watch?v=vid_000002", "duration": 120},
    {"id": "bad;id", "title": "Injected", "webpage_url": "https://www.youtube.com/watch?v=bad"},
    {"id": "vid_000003", "title": "SSRF", "webpage_url": "http://127.0.0.1/secret"},
]
for item in lines:
    print(json.dumps(item))
""",
    )
    ad_m = AgentReachAdapter(executable_overrides={"yt-dlp": cli_multi})
    rm = ad_m.execute_action(tenant_id="t1", agent_id="ag1", channel_id="youtube", action="search", query="multi")
    assert rm["status"] == "success"
    assert rm["data"]["count"] == 2
    assert [v["id"] for v in rm["data"]["results"]] == ["vid_000001", "vid_000002"]

    # Malformed output
    cli_bad = _write_cli(tmp_path, "yt_bad.py", "print('{broken-json')")
    adb = AgentReachAdapter(executable_overrides={"yt-dlp": cli_bad})
    rb = adb.execute_action(tenant_id="t1", agent_id="ag1", channel_id="youtube", action="search", query="bad")
    assert rb["status"] == "error" and rb["error_code"] == "MALFORMED_OUTPUT"


def test_github_auth_required_and_secure_token_resolution(tmp_path: Path) -> None:
    # Unauthenticated gh -> AUTH_REQUIRED
    cli_unauth = _write_cli(
        tmp_path,
        "gh_unauth.py",
        "import sys; sys.stderr.write('To get started with GitHub CLI, please run: gh auth login'); sys.exit(1)",
    )
    ad_no_tok = AgentReachAdapter(executable_overrides={"gh": cli_unauth})
    assert ad_no_tok.get_channel_status("t1", "github")["health"] == "auth_required"
    r_unauth = ad_no_tok.execute_action(tenant_id="t1", agent_id="ag1", channel_id="github", action="search", query="nexus")
    assert r_unauth["status"] == "error" and r_unauth["error_code"] == "AUTH_REQUIRED"

    # Authorized gh_token_resolver -> token passed in clean_env, never leaked in response
    cli_auth = _write_cli(
        tmp_path,
        "gh_auth.py",
        """
import json, os, sys
if os.environ.get("GH_TOKEN") != "ghp_ephemeral_test_token_123456":
    sys.stderr.write("401 Bad credentials")
    sys.exit(1)
print(json.dumps({"items": [{"name": "mem0", "url": "https://github.com/mem0ai/mem0"}], "tok": os.environ.get("GH_TOKEN")}))
""",
    )
    ad_tok = AgentReachAdapter(
        executable_overrides={"gh": cli_auth},
        gh_token_resolver=lambda _tid: "ghp_ephemeral_test_token_123456",
    )
    assert ad_tok.get_channel_status("t1", "github")["health"] == "ready"
    r_ok = ad_tok.execute_action(tenant_id="t1", agent_id="ag1", channel_id="github", action="search", query="mem0")
    assert r_ok["status"] == "success"
    assert "ghp_ephemeral_test_token_123456" not in json.dumps(r_ok)

    # Read-only repo view
    r_read = ad_tok.execute_action(
        tenant_id="t1",
        agent_id="ag1",
        channel_id="github",
        action="read",
        url="https://github.com/mem0ai/mem0",
    )
    assert r_read["status"] == "success"


def test_web_reddit_doctor_status_and_mem0_separate_health() -> None:
    ad = AgentReachAdapter(doctor_runner=lambda: {"reddit": "not_added", "web": "needs_setup"})
    st_red = ad.get_channel_status("t1", "reddit")
    assert st_red["health"] == "not_added"
    assert st_red["enabled"] is False
    assert st_red["installed"] is False

    st_web = ad.get_channel_status("t1", "web")
    assert st_web["health"] == "setup_required"

    # Mem0 separate semantic vs fallback health (no OPENAI_API_KEY needed for fallback)
    repo = _RealRuntimeRepo()
    mem0 = Mem0Adapter(memory_store=AgentMemoryStore(model_repo=repo))
    h = mem0.get_memory_health()
    assert h["status"] == "healthy"
    assert h["fallback_health"] == "healthy"
    assert h["semantic_health"] in ("unconfigured", "not_installed")

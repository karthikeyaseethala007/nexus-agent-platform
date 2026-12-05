"""Agent-Reach External Application Access Adapter & MCP Tool Bridge (Stage 3H.6).

Upstream reference: https://github.com/Panniantong/Agent-Reach (MIT License)
Integrates external channel discovery, health checks, SSRF-validated read-only
search/read tools, and approval-gated write protections into Nexus's
TenantScopedMCPRegistry and MCPToolBridge.
"""

from __future__ import annotations

import contextvars
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.core.media_providers import validate_provider_download_url

AGENT_REACH_UPSTREAM_REPO = "https://github.com/Panniantong/Agent-Reach"
AGENT_REACH_LICENSE = "MIT"

_AGENT_REACH_CTX: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "nexus_agent_reach_ctx", default=None
)

AGENT_REACH_TOOL_NAMES: Tuple[str, ...] = (
    "external_channels_list",
    "external_channel_status",
    "external_search",
    "external_read",
    "github_search",
    "github_read",
    "youtube_search",
    "youtube_transcript",
    "reddit_search",
    "rss_read",
)

_SHELL_INJECTION_RE = re.compile(r"[;&|`$\n\r]")
_SENSITIVE_PATTERN_RE = re.compile(
    r"(?i)((?:cookie|set-cookie)\s*[:=]\s*[^;\n\r]+|authorization\s*[:=]\s*\S+(?:\s+\S+)?|bearer\s+[a-z0-9._-]+|sk-[a-z0-9_-]{8,}|ghp_[a-z0-9_]{10,})"
)


@dataclass(frozen=True)
class ChannelSpec:
    channel_id: str
    display_name: str
    description: str
    backend: str
    fallback_backend: Optional[str]
    auth_required: bool
    read_only: bool = True
    default_enabled: bool = True
    cli_binary: Optional[str] = None
    python_module: Optional[str] = None


AGENT_REACH_CHANNELS: Dict[str, ChannelSpec] = {
    "web": ChannelSpec(
        channel_id="web",
        display_name="Web Search & Reader",
        description="Read-only web search and clean markdown page extraction.",
        backend="agent-reach",
        fallback_backend="jina-reader",
        auth_required=False,
        cli_binary="agent-reach",
    ),
    "github": ChannelSpec(
        channel_id="github",
        display_name="GitHub",
        description="Search public repositories, issues, and pull requests.",
        backend="gh",
        fallback_backend="agent-reach",
        auth_required=False,
        cli_binary="gh",
    ),
    "youtube": ChannelSpec(
        channel_id="youtube",
        display_name="YouTube",
        description="Search videos and extract metadata or transcripts.",
        backend="yt-dlp",
        fallback_backend="agent-reach",
        auth_required=False,
        cli_binary="yt-dlp",
    ),
    "reddit": ChannelSpec(
        channel_id="reddit",
        display_name="Reddit",
        description="Search public Reddit threads and comments.",
        backend="agent-reach",
        fallback_backend=None,
        auth_required=False,
        cli_binary="agent-reach",
    ),
    "linkedin": ChannelSpec(
        channel_id="linkedin",
        display_name="LinkedIn",
        description="Read public LinkedIn pages (private content requires auth).",
        backend="agent-reach",
        fallback_backend=None,
        auth_required=True,
        default_enabled=False,
        cli_binary="agent-reach",
    ),
    "rss": ChannelSpec(
        channel_id="rss",
        display_name="RSS / Atom Feeds",
        description="Parse standard RSS and Atom feeds.",
        backend="feedparser",
        fallback_backend="agent-reach",
        auth_required=False,
        python_module="feedparser",
    ),
    "social_write": ChannelSpec(
        channel_id="social_write",
        display_name="Social Posting (Approval-Gated)",
        description="Account-changing or posting actions; disabled by default and requires explicit approval.",
        backend="agent-reach",
        fallback_backend=None,
        auth_required=True,
        read_only=False,
        default_enabled=False,
        cli_binary="agent-reach",
    ),
}


def _scrub_output(text: str, max_bytes: int = 32768) -> str:
    cleaned = _SENSITIVE_PATTERN_RE.sub("[REDACTED]", text or "")
    encoded = cleaned.encode("utf-8", errors="ignore")
    if len(encoded) > max_bytes:
        cleaned = encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n...[truncated]"
    return cleaned


def _validate_safe_query(query: str) -> str:
    q = (query or "").strip()
    if not q:
        raise ValueError("Query must be non-empty.")
    if len(q) > 512:
        raise ValueError("Query exceeds maximum length of 512 characters.")
    if _SHELL_INJECTION_RE.search(q):
        raise ValueError("Query contains disallowed control or shell metacharacters.")
    return q


def _validate_external_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        raise ValueError("URL must be non-empty.")
    if _SHELL_INJECTION_RE.search(u):
        raise ValueError("URL contains disallowed control or shell metacharacters.")
    return validate_provider_download_url(u)


class AgentReachAdapter:
    """Tenant-aware, SSRF-safe external application access adapter."""

    def __init__(
        self,
        *,
        transport: Optional[Callable[[Dict[str, Any]], Any]] = None,
        executable_overrides: Optional[Dict[str, str]] = None,
        gh_token_resolver: Optional[Callable[[str], Optional[str]]] = None,
        doctor_runner: Optional[Callable[[], Dict[str, str]]] = None,
        timeout_seconds: float = 10.0,
        max_output_bytes: int = 32768,
    ) -> None:
        self._transport = transport
        self._executable_overrides = dict(executable_overrides or {})
        self._gh_token_resolver = gh_token_resolver
        self._doctor_runner = doctor_runner
        self._doctor_cache: Optional[Dict[str, str]] = None
        self.timeout_seconds = float(timeout_seconds)
        self.max_output_bytes = int(max_output_bytes)
        self._tenant_channel_overrides: Dict[Tuple[str, str], bool] = {}
        self._recent_executions: Dict[str, List[Dict[str, Any]]] = {}

    def _resolve_gh_token(self, tenant_id: str) -> Optional[str]:
        if self._gh_token_resolver is not None:
            tok = self._gh_token_resolver(tenant_id)
            if tok and str(tok).strip():
                return str(tok).strip()
        for k in ("GH_TOKEN", "GITHUB_TOKEN"):
            val = os.environ.get(k, "").strip()
            if val:
                return val
        return None

    def _get_doctor_statuses(self) -> Dict[str, str]:
        if self._doctor_cache is not None:
            return self._doctor_cache
        if self._doctor_runner is not None:
            self._doctor_cache = dict(self._doctor_runner() or {})
            return self._doctor_cache
        ar_bin = self._resolve_binary("agent-reach")
        if not ar_bin or "agent-reach" in self._executable_overrides:
            self._doctor_cache = {}
            return self._doctor_cache
        try:
            proc = subprocess.run(
                [ar_bin, "doctor"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=3.0,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"},
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                chans = (data.get("result") or {}).get("channels") or []
                self._doctor_cache = {
                    str(c["channel"]): str(c.get("status") or "unknown")
                    for c in chans
                    if isinstance(c, dict) and c.get("channel")
                }
                return self._doctor_cache
        except Exception:
            pass
        self._doctor_cache = {}
        return self._doctor_cache

    def _resolve_binary(self, name: Optional[str]) -> Optional[str]:
        if not name:
            return None
        if name in self._executable_overrides:
            override = self._executable_overrides[name]
            return override if (override and os.path.isfile(override)) else None
        return shutil.which(name)

    def _detect_backend_available(self, spec: ChannelSpec) -> Tuple[bool, Optional[str]]:
        if self._resolve_binary(spec.cli_binary):
            return True, spec.cli_binary
        if spec.python_module and importlib.util.find_spec(spec.python_module) is not None:
            return True, spec.python_module
        if self._resolve_binary(spec.fallback_backend):
            return True, spec.fallback_backend
        return False, None

    def is_channel_enabled(self, tenant_id: str, channel_id: str) -> bool:
        spec = AGENT_REACH_CHANNELS.get(channel_id)
        if spec is None:
            return False
        key = (tenant_id, channel_id)
        if key in self._tenant_channel_overrides:
            return self._tenant_channel_overrides[key]
        if self._transport is None and channel_id == "reddit":
            doc = self._get_doctor_statuses()
            if doc.get("reddit") in ("not_added", "needs_setup"):
                return False
        return spec.default_enabled

    def set_channel_enabled(self, tenant_id: str, channel_id: str, enabled: bool) -> Dict[str, Any]:
        if channel_id not in AGENT_REACH_CHANNELS:
            raise ValueError(f"Unknown Agent-Reach channel '{channel_id}'.")
        self._tenant_channel_overrides[(tenant_id, channel_id)] = bool(enabled)
        return self.get_channel_status(tenant_id, channel_id)

    def get_channel_status(self, tenant_id: str, channel_id: str) -> Dict[str, Any]:
        spec = AGENT_REACH_CHANNELS.get(channel_id)
        if spec is None:
            raise ValueError(f"Unknown Agent-Reach channel '{channel_id}'.")
        installed, active_backend = self._detect_backend_available(spec)
        enabled = self.is_channel_enabled(tenant_id, channel_id)
        doc = self._get_doctor_statuses() if self._transport is None else {}
        doc_state = doc.get(channel_id)

        auth_req = spec.auth_required
        if channel_id == "github" and self._transport is None and not self._resolve_gh_token(tenant_id):
            auth_req = True

        if self._transport is not None and enabled:
            health = "ready_adapter"
        elif doc_state == "not_added":
            installed = False
            health = "not_added"
        elif doc_state == "needs_setup":
            health = "setup_required"
        elif not installed:
            health = "missing_dependency"
        elif auth_req:
            health = "auth_required"
        elif not enabled:
            health = "disabled"
        else:
            health = "ready"
        return {
            "channel_id": spec.channel_id,
            "display_name": spec.display_name,
            "description": spec.description,
            "primary_backend": spec.backend,
            "fallback_backend": spec.fallback_backend,
            "installed": installed,
            "active_backend": active_backend,
            "auth_required": auth_req,
            "read_only": spec.read_only,
            "enabled": enabled,
            "health": health,
        }

    def discover_channels(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [self.get_channel_status(tenant_id, cid) for cid in AGENT_REACH_CHANNELS]

    def list_recent_executions(self, tenant_id: str) -> List[Dict[str, Any]]:
        return list(self._recent_executions.get(tenant_id, []))

    def _record_execution(self, tenant_id: str, entry: Dict[str, Any]) -> None:
        buf = self._recent_executions.setdefault(tenant_id, [])
        buf.insert(0, entry)
        del buf[25:]

    def execute_action(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        channel_id: str,
        action: str,
        query: Optional[str] = None,
        url: Optional[str] = None,
        user_confirmed: bool = False,
    ) -> Dict[str, Any]:
        spec = AGENT_REACH_CHANNELS.get(channel_id)
        if spec is None:
            raise ValueError(f"Unknown channel '{channel_id}'.")
        if not self.is_channel_enabled(tenant_id, channel_id):
            raise PermissionError(f"Channel '{channel_id}' is disabled for tenant '{tenant_id}'.")

        is_write = (not spec.read_only) or action in ("post", "publish", "message", "account_update")
        if is_write and not user_confirmed:
            raise PermissionError(
                f"Write/account action '{action}' on channel '{channel_id}' requires explicit human approval."
            )

        clean_query = _validate_safe_query(query) if query is not None else None
        clean_url = _validate_external_url(url) if url is not None else None
        if clean_query is None and clean_url is None and action not in ("channels", "status"):
            raise ValueError("Either 'query' or 'url' is required.")

        payload = {
            "tenant_id": tenant_id,
            "agent_id": agent_id,
            "channel_id": channel_id,
            "action": action,
            "query": clean_query,
            "url": clean_url,
            "timeout_seconds": self.timeout_seconds,
        }

        if self._transport is None:
            st = self.get_channel_status(tenant_id, channel_id)
            if st["health"] == "not_added":
                out = {
                    "status": "error",
                    "error_code": "NOT_ADDED",
                    "channel_id": channel_id,
                    "message": f"Channel '{channel_id}' is not added in agent-reach doctor.",
                }
                self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                return out
            installed, active_backend = self._detect_backend_available(spec)
            if not installed:
                out = {
                    "status": "error",
                    "error_code": "MISSING_DEPENDENCY",
                    "channel_id": channel_id,
                    "message": f"Backend '{spec.backend}' is not installed in this isolated environment.",
                }
                self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                return out
            if spec.auth_required:
                out = {
                    "status": "error",
                    "error_code": "AUTH_REQUIRED",
                    "channel_id": channel_id,
                    "message": f"Channel '{channel_id}' requires configured external authentication.",
                }
                self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                return out

            if active_backend == "feedparser":
                import feedparser  # type: ignore

                feed = feedparser.parse(clean_url)
                entries = [
                    {"title": getattr(e, "title", ""), "link": getattr(e, "link", "")}
                    for e in (getattr(feed, "entries", []) or [])[:10]
                ]
                result = {
                    "status": "success",
                    "channel_id": channel_id,
                    "action": action,
                    "backend": "feedparser",
                    "data": {"feed_title": getattr(getattr(feed, "feed", None), "title", ""), "entries": entries},
                }
                self._record_execution(
                    tenant_id,
                    {"ts": time.time(), "agent_id": agent_id, "channel_id": channel_id, "action": action, "status": "success"},
                )
                return result

            bin_path = self._resolve_binary(active_backend)
            if not bin_path:
                out = {
                    "status": "error",
                    "error_code": "MISSING_DEPENDENCY",
                    "channel_id": channel_id,
                    "message": f"Executable for '{active_backend}' not found.",
                }
                self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                return out

            if active_backend == "gh" and action == "search" and clean_query is not None:
                argv = [bin_path, "search", "repos", clean_query, "--json", "name,url,description", "--limit", "3"]
            elif active_backend == "gh" and action == "read" and clean_url is not None:
                # Extract owner/repo from validated GitHub URL
                m = re.match(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/.*)?$", clean_url)
                if not m:
                    raise ValueError("Invalid GitHub repository URL.")
                argv = [bin_path, "repo", "view", m.group(1), "--json", "name,url,description,stargazerCount"]
            elif active_backend == "yt-dlp" and action == "search" and clean_query is not None:
                argv = [bin_path, "--dump-json", "--flat-playlist", "--no-warnings", f"ytsearch3:{clean_query}"]
            elif active_backend == "yt-dlp" and action == "read" and clean_url is not None:
                argv = [bin_path, "--dump-single-json", "--no-warnings", "--skip-download", clean_url]
            else:
                argv = [bin_path, channel_id, action]
                if clean_query is not None:
                    argv.append(clean_query)
                if clean_url is not None:
                    argv.append(clean_url)

            clean_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
            }
            if active_backend == "gh":
                gh_tok = self._resolve_gh_token(tenant_id)
                if not gh_tok and "gh" not in self._executable_overrides:
                    out = {
                        "status": "error",
                        "error_code": "AUTH_REQUIRED",
                        "channel_id": channel_id,
                        "message": "GitHub CLI requires GH_TOKEN or authenticated gh session.",
                    }
                    self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                    return out
                if gh_tok:
                    clean_env["GH_TOKEN"] = gh_tok
            try:
                proc = subprocess.run(
                    argv,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                    env=clean_env,
                )
            except subprocess.TimeoutExpired:
                out = {
                    "status": "error",
                    "error_code": "TIMEOUT",
                    "channel_id": channel_id,
                    "message": f"Channel '{channel_id}' timed out after {self.timeout_seconds}s.",
                }
                self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                return out

            if proc.returncode != 0:
                err_msg = _scrub_output(proc.stderr or f"Exited with code {proc.returncode}", 1024)
                err_code = "UPSTREAM_ERROR"
                if active_backend == "gh" and any(
                    hint in (proc.stderr or "").lower()
                    for hint in ("gh auth login", "gh_token", "bad credentials", "401", "authentication")
                ):
                    err_code = "AUTH_REQUIRED"
                out = {
                    "status": "error",
                    "error_code": err_code,
                    "channel_id": channel_id,
                    "message": err_msg,
                }
                self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                return out

            raw_stdout = proc.stdout or ""
            if len(raw_stdout.encode("utf-8", errors="ignore")) > self.max_output_bytes:
                raw_stdout = raw_stdout.encode("utf-8", errors="ignore")[: self.max_output_bytes].decode("utf-8", errors="ignore")

            stripped = raw_stdout.strip()
            if not stripped:
                parsed_raw: Any = {"results": [], "count": 0} if active_backend == "yt-dlp" else {}
            else:
                try:
                    parsed_raw = json.loads(stripped)
                except json.JSONDecodeError:
                    # Support NDJSON output (e.g., yt-dlp multi-result search)
                    nd_items: List[Any] = []
                    nd_failed = False
                    for line in stripped.splitlines():
                        line_s = line.strip()
                        if not line_s:
                            continue
                        try:
                            nd_items.append(json.loads(line_s))
                        except json.JSONDecodeError:
                            nd_failed = True
                            break
                    if nd_failed or not nd_items:
                        out = {
                            "status": "error",
                            "error_code": "MALFORMED_OUTPUT",
                            "channel_id": channel_id,
                            "message": "Channel executable returned malformed JSON output.",
                        }
                        self._record_execution(tenant_id, {"ts": time.time(), "agent_id": agent_id, **out})
                        return out
                    parsed_raw = {"results": nd_items, "count": len(nd_items)}

            # Normalize and validate YouTube video identifiers and URLs
            if active_backend == "yt-dlp":
                if isinstance(parsed_raw, dict) and "entries" in parsed_raw and isinstance(parsed_raw["entries"], list):
                    raw_items = parsed_raw["entries"]
                elif isinstance(parsed_raw, dict) and "results" in parsed_raw and isinstance(parsed_raw["results"], list):
                    raw_items = parsed_raw["results"]
                elif isinstance(parsed_raw, dict) and (parsed_raw.get("id") or parsed_raw.get("webpage_url")):
                    raw_items = [parsed_raw]
                else:
                    raw_items = []
                validated_videos: List[Dict[str, Any]] = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    vid = str(item.get("id") or "")
                    vurl = item.get("webpage_url") or item.get("url")
                    if vid and not re.match(r"^[A-Za-z0-9_-]{6,32}$", vid):
                        continue
                    if isinstance(vurl, str) and vurl.startswith("http"):
                        try:
                            vurl = _validate_external_url(vurl)
                        except Exception:
                            continue
                    validated_videos.append(
                        {
                            "id": vid,
                            "title": str(item.get("title") or ""),
                            "url": vurl,
                            "duration": item.get("duration"),
                        }
                    )
                parsed_raw = {"results": validated_videos, "count": len(validated_videos)}

            def _scrub_obj(val: Any) -> Any:
                if isinstance(val, str):
                    return _scrub_output(val, self.max_output_bytes)
                if isinstance(val, dict):
                    return {k: _scrub_obj(v) for k, v in val.items()}
                if isinstance(val, list):
                    return [_scrub_obj(v) for v in val]
                return val

            parsed = _scrub_obj(parsed_raw)

            result = {
                "status": "success",
                "channel_id": channel_id,
                "action": action,
                "backend": active_backend,
                "data": parsed,
            }
            self._record_execution(
                tenant_id,
                {"ts": time.time(), "agent_id": agent_id, "channel_id": channel_id, "action": action, "status": "success"},
            )
            return result

        raw_res = self._transport(payload)
        if isinstance(raw_res, dict):
            scrubbed = {
                k: (_scrub_output(v, self.max_output_bytes) if isinstance(v, str) else v)
                for k, v in raw_res.items()
            }
        else:
            scrubbed = {"content": _scrub_output(str(raw_res), self.max_output_bytes)}

        result = {
            "status": "success",
            "channel_id": channel_id,
            "action": action,
            "data": scrubbed,
        }
        self._record_execution(
            tenant_id,
            {"ts": time.time(), "agent_id": agent_id, "channel_id": channel_id, "action": action, "status": "success"},
        )
        return result


def register_agent_reach_tools_in_mcp(
    registry: Any,
    adapter: AgentReachAdapter,
    *,
    tenant_id: str,
    server_id: str = "nexus_agent_reach",
) -> None:
    """Registers narrowly scoped, read-only Agent-Reach tools in TenantScopedMCPRegistry."""

    def _ctx() -> Tuple[str, str, bool]:
        c = _AGENT_REACH_CTX.get()
        if not isinstance(c, dict) or not c.get("tenant_id"):
            raise PermissionError("Agent-Reach MCP tools require server-side tenant execution context.")
        return str(c["tenant_id"]), str(c.get("agent_id") or "unknown"), bool(c.get("user_confirmed", False))

    def _channels_list() -> Dict[str, Any]:
        tid, _, _ = _ctx()
        return {"channels": adapter.discover_channels(tid)}

    def _channel_status(channel_id: str) -> Dict[str, Any]:
        tid, _, _ = _ctx()
        return adapter.get_channel_status(tid, channel_id)

    def _search(channel_id: str, query: str) -> Dict[str, Any]:
        tid, aid, conf = _ctx()
        return adapter.execute_action(
            tenant_id=tid, agent_id=aid, channel_id=channel_id, action="search", query=query, user_confirmed=conf
        )

    def _read(channel_id: str, url: str) -> Dict[str, Any]:
        tid, aid, conf = _ctx()
        return adapter.execute_action(
            tenant_id=tid, agent_id=aid, channel_id=channel_id, action="read", url=url, user_confirmed=conf
        )

    tools = {
        "external_channels_list": {
            "description": "List available external Agent-Reach channels and health.",
            "risk_level": "read_only",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "handler": _channels_list,
        },
        "external_channel_status": {
            "description": "Check availability and backend health of an external channel.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {"channel_id": {"type": "string", "minLength": 1}},
                "required": ["channel_id"],
                "additionalProperties": False,
            },
            "handler": _channel_status,
        },
        "external_search": {
            "description": "Read-only search on an authorized external channel.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "minLength": 1},
                    "query": {"type": "string", "minLength": 1},
                },
                "required": ["channel_id", "query"],
                "additionalProperties": False,
            },
            "handler": _search,
        },
        "external_read": {
            "description": "Read-only fetch of an external URL via an authorized channel.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "minLength": 1},
                    "url": {"type": "string", "minLength": 1},
                },
                "required": ["channel_id", "url"],
                "additionalProperties": False,
            },
            "handler": _read,
        },
        "github_search": {
            "description": "Search public GitHub repositories, issues, or PRs.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string", "minLength": 1}},
                "required": ["query"],
                "additionalProperties": False,
            },
            "handler": lambda query: _search("github", query),
        },
        "github_read": {
            "description": "Read a public GitHub repository, issue, or PR URL.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {"url": {"type": "string", "minLength": 1}},
                "required": ["url"],
                "additionalProperties": False,
            },
            "handler": lambda url: _read("github", url),
        },
        "youtube_search": {
            "description": "Search YouTube videos.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string", "minLength": 1}},
                "required": ["query"],
                "additionalProperties": False,
            },
            "handler": lambda query: _search("youtube", query),
        },
        "youtube_transcript": {
            "description": "Fetch metadata and transcript for a YouTube URL.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {"url": {"type": "string", "minLength": 1}},
                "required": ["url"],
                "additionalProperties": False,
            },
            "handler": lambda url: _read("youtube", url),
        },
        "reddit_search": {
            "description": "Search public Reddit threads.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string", "minLength": 1}},
                "required": ["query"],
                "additionalProperties": False,
            },
            "handler": lambda query: _search("reddit", query),
        },
        "rss_read": {
            "description": "Read an RSS or Atom feed URL.",
            "risk_level": "read_only",
            "input_schema": {
                "type": "object",
                "properties": {"url": {"type": "string", "minLength": 1}},
                "required": ["url"],
                "additionalProperties": False,
            },
            "handler": lambda url: _read("rss", url),
        },
    }
    registry.register_server_tools(tenant_id=tenant_id, server_id=server_id, tools=tools)

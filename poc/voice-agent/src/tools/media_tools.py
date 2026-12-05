"""
Native Agent Media Tools & MCP Integration (Stage 3H.1).

Exposes 9 narrowly scoped, tenant-authorized media tools through Nexus's
existing `TenantScopedMCPRegistry` and `MCPToolBridge`:
- media_create_project
- media_update_project
- media_list_projects
- media_estimate_cost
- media_prepare_assets
- media_get_job_status
- media_submit_render
- media_list_assets
- media_get_asset

Never exposes arbitrary filesystem access or unrestricted FFmpeg commands.
"""

from __future__ import annotations

import contextvars
from typing import Any, Callable, Dict, List, Optional

_MEDIA_CTX: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "_MEDIA_TOOL_CTX", default=None
)

from src.core.agent_config import resolve_authorized_agent_config
from src.core.agent_workspace import AgentMemoryStore
from src.core.media_workspace import IsolatedMediaCoordinator, MediaExecutionError, MediaJobStatus


MEDIA_TOOL_NAMES = (
    "media_create_project",
    "media_update_project",
    "media_list_projects",
    "media_estimate_cost",
    "media_prepare_assets",
    "media_get_job_status",
    "media_submit_render",
    "media_list_assets",
    "media_get_asset",
)


def _schema(props: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


def build_media_tool_manifests() -> Dict[str, Dict[str, Any]]:
    return {
        "media_create_project": {
            "description": "Create a tenant-scoped multi-scene media project from a script.",
            "risk_level": "idempotent_modification",
            "input_schema": _schema(
                {
                    "title": {"type": "string", "minLength": 1, "maxLength": 128},
                    "script_text": {"type": "string", "minLength": 1, "maxLength": 16384},
                    "workflow_type": {"type": "string", "maxLength": 64},
                    "scene_assets": {"type": "array", "items": {"type": "string"}},
                    "scene_durations": {"type": "array", "items": {"type": "number"}},
                    "session_id": {"type": "string", "maxLength": 128},
                },
                ["title", "script_text"],
            ),
        },
        "media_update_project": {
            "description": "Update an existing media project with optimistic version check.",
            "risk_level": "idempotent_modification",
            "input_schema": _schema(
                {
                    "project_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "title": {"type": "string", "minLength": 1, "maxLength": 128},
                    "expected_version": {"type": "integer"},
                },
                ["project_id"],
            ),
        },
        "media_list_projects": {
            "description": "List tenant-owned media projects.",
            "risk_level": "read_only",
            "input_schema": _schema({}, []),
        },
        "media_estimate_cost": {
            "description": "Estimate missing asset generation cost for a media project.",
            "risk_level": "read_only",
            "input_schema": _schema(
                {
                    "project_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "visual_kind": {"type": "string", "enum": ["image", "video"]},
                    "generate_voiceover": {"type": "boolean"},
                },
                ["project_id"],
            ),
        },
        "media_prepare_assets": {
            "description": "Generate missing scene visuals/voiceover via configured providers (approval-gated).",
            "risk_level": "idempotent_modification",
            "input_schema": _schema(
                {
                    "project_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "visual_kind": {"type": "string", "enum": ["image", "video"]},
                    "generate_voiceover": {"type": "boolean"},
                    "max_cost_usd": {"type": "number"},
                },
                ["project_id"],
            ),
        },
        "media_get_job_status": {
            "description": "Retrieve durable media job status without triggering redispatch.",
            "risk_level": "read_only",
            "input_schema": _schema(
                {"job_id": {"type": "string", "minLength": 1, "maxLength": 128}},
                ["job_id"],
            ),
        },
        "media_submit_render": {
            "description": "Queue a media project for isolated worker rendering (approval-gated).",
            "risk_level": "idempotent_modification",
            "input_schema": _schema(
                {
                    "project_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "idempotency_key": {"type": "string", "maxLength": 128},
                },
                ["project_id"],
            ),
        },
        "media_list_assets": {
            "description": "Search and list tenant-owned media assets.",
            "risk_level": "read_only",
            "input_schema": _schema(
                {
                    "project_id": {"type": "string", "maxLength": 128},
                    "query": {"type": "string", "maxLength": 128},
                },
                [],
            ),
        },
        "media_get_asset": {
            "description": "Retrieve sanitized metadata for a tenant-owned media asset.",
            "risk_level": "read_only",
            "input_schema": _schema(
                {"asset_id": {"type": "string", "minLength": 1, "maxLength": 128}},
                ["asset_id"],
            ),
        },
    }


def register_media_tools_in_mcp(
    *,
    registry: Any,
    tenant_id: str,
    coordinator: IsolatedMediaCoordinator,
    memory_store: Optional[AgentMemoryStore] = None,
    server_id: str = "nexus-media",
) -> None:
    """
    Registers the 9 scoped media tools into `TenantScopedMCPRegistry` for `tenant_id`.
    """
    manifests = build_media_tool_manifests()

    async def _handle(tool_name: str, args: Dict[str, Any], ctx_tenant: str, ctx_agent: str, confirmed: bool) -> Dict[str, Any]:
        if tool_name == "media_create_project":
            proj = coordinator.create_project(
                tenant_id=ctx_tenant,
                title=args["title"],
                script_text=args["script_text"],
                workflow_type=args.get("workflow_type") or "script_voiceover_visual",
                scene_assets=args.get("scene_assets"),
                scene_durations=args.get("scene_durations"),
            )
            if memory_store is not None and args.get("session_id"):
                memory_store.put(
                    tenant_id=ctx_tenant,
                    agent_id=ctx_agent,
                    namespace="conversation_media",
                    key=f"session:{args['session_id']}:project",
                    value={"project_id": proj.project_id, "title": proj.title},
                )
            return {"project_id": proj.project_id, "title": proj.title, "scene_count": len(proj.scenes), "status": proj.status}

        if tool_name == "media_update_project":
            proj = coordinator.update_project(
                tenant_id=ctx_tenant,
                project_id=args["project_id"],
                title=args.get("title"),
                expected_version=args.get("expected_version"),
            )
            return {"project_id": proj.project_id, "version": proj.version, "status": proj.status}

        if tool_name == "media_list_projects":
            projs = coordinator.list_projects(tenant_id=ctx_tenant)
            return {
                "projects": [
                    {"project_id": p.project_id, "title": p.title, "status": p.status, "render_job_id": p.render_job_id}
                    for p in projs
                ]
            }

        if tool_name == "media_estimate_cost":
            return coordinator.estimate_project_cost(
                tenant_id=ctx_tenant,
                project_id=args["project_id"],
                visual_kind=args.get("visual_kind") or "image",
                generate_voiceover=bool(args.get("generate_voiceover", False)),
            )

        if tool_name == "media_prepare_assets":
            proj = await coordinator.prepare_project_assets(
                tenant_id=ctx_tenant,
                project_id=args["project_id"],
                visual_kind=args.get("visual_kind") or "image",
                generate_voiceover=bool(args.get("generate_voiceover", False)),
                max_cost_usd=float(args.get("max_cost_usd", 1.0)),
                approved=confirmed,
            )
            return {"project_id": proj.project_id, "status": proj.status, "voiceover_ready": bool(proj.voiceover_path)}

        if tool_name == "media_get_job_status":
            job = coordinator.get_job(tenant_id=ctx_tenant, job_id=args["job_id"])
            if job is None:
                return {"found": False, "job_id": args["job_id"]}
            return {
                "found": True,
                "job_id": job.job_id,
                "status": job.status.value,
                "output_asset_id": job.output_asset_id,
                "error": job.error,
            }

        if tool_name == "media_submit_render":
            job = coordinator.submit_project_render(
                tenant_id=ctx_tenant,
                project_id=args["project_id"],
                agent_id=ctx_agent,
                idempotency_key=args.get("idempotency_key"),
                approved=confirmed,
            )
            return {"job_id": job.job_id, "status": job.status.value, "requires_approval": job.requires_approval}

        if tool_name == "media_list_assets":
            assets = coordinator.search_assets(
                tenant_id=ctx_tenant,
                query=args.get("query") or "",
                project_id=args.get("project_id"),
            )
            return {
                "assets": [
                    {"asset_id": a.asset_id, "filename": a.filename, "mime_type": a.mime_type, "project_id": a.project_id}
                    for a in assets
                ]
            }

        if tool_name == "media_get_asset":
            a = coordinator.get_asset(tenant_id=ctx_tenant, asset_id=args["asset_id"])
            if a is None:
                return {"found": False, "asset_id": args["asset_id"]}
            return {
                "found": True,
                "asset_id": a.asset_id,
                "filename": a.filename,
                "mime_type": a.mime_type,
                "size_bytes": a.size_bytes,
                "project_id": a.project_id,
                "status": a.status,
            }

        raise ValueError(f"Unsupported media tool '{tool_name}'.")

    tools_payload: Dict[str, Dict[str, Any]] = {}
    for name, manifest in manifests.items():
        async def _executor(_n: str = name, **arguments: Any) -> Dict[str, Any]:
            ctx = _MEDIA_CTX.get() or {}
            return await _handle(
                _n,
                arguments,
                str(ctx.get("tenant_id") or tenant_id),
                str(ctx.get("agent_id") or "media-agent"),
                bool(ctx.get("user_confirmed", False)),
            )

        tools_payload[name] = {
            **manifest,
            "handler": _executor,
        }

    registry.register_server_tools(tenant_id=tenant_id, server_id=server_id, tools=tools_payload)


async def run_agent_media_workflow(
    *,
    tenant_id: str,
    agent_id: str,
    session_id: str,
    title: str,
    script_text: str,
    mcp_bridge: Any,
    model_repo: Any,
    coordinator: IsolatedMediaCoordinator,
    worker: Optional[Any] = None,
    visual_kind: str = "image",
    generate_voiceover: bool = False,
    user_confirmed: bool = False,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Executes the full authorized agent-to-media workflow through Nexus's
    agent authorization + MCPToolBridge + IsolatedMediaCoordinator + IsolatedMediaWorker.
    """
    resolve_authorized_agent_config(
        tenant_id=tenant_id,
        agent_id=agent_id,
        model_repo=model_repo,
        require_voice_certified=False,
    )

    token = _MEDIA_CTX.set(
        {"tenant_id": tenant_id, "agent_id": agent_id, "user_confirmed": bool(user_confirmed)}
    )
    try:
        created = await mcp_bridge.execute_tool(
            "media_create_project",
            {"title": title, "script_text": script_text, "session_id": session_id},
            tenant_id=tenant_id,
            agent_id=agent_id,
            user_confirmed=True,
        )
        if created.get("status") != "success":
            return created
        proj_id = created["data"]["project_id"]

        est = await mcp_bridge.execute_tool(
            "media_estimate_cost",
            {"project_id": proj_id, "visual_kind": visual_kind, "generate_voiceover": generate_voiceover},
            tenant_id=tenant_id,
            agent_id=agent_id,
        )
        if est.get("status") != "success":
            return est
        estimate = est["data"]

        if not user_confirmed:
            return {
                "status": "AWAITING_APPROVAL",
                "project_id": proj_id,
                "estimate": estimate,
                "message": "Human approval required before paid asset generation and rendering.",
            }

        prep = await mcp_bridge.execute_tool(
            "media_prepare_assets",
            {"project_id": proj_id, "visual_kind": visual_kind, "generate_voiceover": generate_voiceover},
            tenant_id=tenant_id,
            agent_id=agent_id,
            user_confirmed=True,
        )
        if prep.get("status") != "success":
            return prep

        render = await mcp_bridge.execute_tool(
            "media_submit_render",
            {"project_id": proj_id, "idempotency_key": idempotency_key or f"agent-render:{proj_id}"},
            tenant_id=tenant_id,
            agent_id=agent_id,
            user_confirmed=True,
        )
        if render.get("status") != "success":
            return render
        job_id = render["data"]["job_id"]

        if worker is not None:
            await worker.run_once(tenant_id=tenant_id)

        job_status = await mcp_bridge.execute_tool(
            "media_get_job_status",
            {"job_id": job_id},
            tenant_id=tenant_id,
            agent_id=agent_id,
        )
        asset_info = None
        asset_id = (job_status.get("data") or {}).get("output_asset_id")
        if asset_id:
            asset_resp = await mcp_bridge.execute_tool(
                "media_get_asset",
                {"asset_id": asset_id},
                tenant_id=tenant_id,
                agent_id=agent_id,
            )
            asset_info = asset_resp.get("data")

        return {
            "status": (job_status.get("data") or {}).get("status", "UNKNOWN"),
            "project_id": proj_id,
            "job_id": job_id,
            "estimate": estimate,
            "asset": asset_info,
        }
    finally:
        _MEDIA_CTX.reset(token)

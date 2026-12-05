"""
Tenant-Scoped Agent Configuration Resolution & Authorization (Phase 3B.2.3 P0.3 / H3).

Resolves agent identity strictly within an authenticated `tenant_id`, verifies active
status, non-empty `model_id`, explicit `credential_mode` (`CENTRAL` vs `TENANT`),
tenant model allowlists, enabled `control_model_configs`, and permitted credential modes
before allowing a voice session or ModelManager execution to proceed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


class AgentConfigurationError(ValueError):
    """Raised when an agent or its model/credential configuration is missing, disabled, or unauthorized."""


N8N_RISK_LEVELS = frozenset({
    "low",
    "medium",
    "high",
    "read_only",
    "idempotent_modification",
    "destructive_financial",
})
HIGH_RISK_LEVELS = frozenset({"high", "destructive_financial"})


@dataclass(frozen=True)
class N8NWorkflowPolicy:
    """Authoritative, tenant-scoped execution and approval policy for an n8n workflow."""

    workflow_id: str
    enabled: bool = True
    risk_level: str = "low"
    requires_human_approval: bool = False
    approval_policy_id: Optional[str] = None
    tenant_id: Optional[str] = None
    agent_id: Optional[str] = None
    approval_ttl_sec: Optional[float] = None

    def __post_init__(self) -> None:
        wf = (self.workflow_id or "").strip()
        if not wf:
            raise AgentConfigurationError("N8NWorkflowPolicy requires a non-empty workflow_id.")
        object.__setattr__(self, "workflow_id", wf)

        norm_risk = (self.risk_level or "").strip().lower()
        if norm_risk not in N8N_RISK_LEVELS:
            raise AgentConfigurationError(
                f"Invalid n8n workflow risk_level '{self.risk_level}' for '{wf}'. "
                f"Allowed: {sorted(N8N_RISK_LEVELS)}"
            )
        object.__setattr__(self, "risk_level", norm_risk)

        # High-risk workflows unconditionally require human approval
        if norm_risk in HIGH_RISK_LEVELS:
            object.__setattr__(self, "requires_human_approval", True)

        if self.approval_ttl_sec is not None and self.approval_ttl_sec <= 0:
            raise AgentConfigurationError(
                f"N8NWorkflowPolicy '{wf}' approval_ttl_sec must be strictly positive."
            )
        if self.approval_policy_id is not None:
            pid = str(self.approval_policy_id).strip()
            object.__setattr__(self, "approval_policy_id", pid or None)
        if self.tenant_id is not None:
            tid = str(self.tenant_id).strip()
            object.__setattr__(self, "tenant_id", tid or None)
        if self.agent_id is not None:
            aid = str(self.agent_id).strip()
            object.__setattr__(self, "agent_id", aid or None)


@dataclass(frozen=True)
class AuthorizedAgentConfig:
    tenant_id: str
    agent_id: str
    name: str
    model_id: str
    credential_mode: str
    system_prompt: str
    voice_config: Dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    enabled_tools: Optional[Tuple[str, ...]] = None
    mcp_servers: Tuple[str, ...] = ()
    n8n_workflows: Tuple[str, ...] = ()
    n8n_webhook_url: Optional[str] = None
    n8n_workflow_policies: Dict[str, N8NWorkflowPolicy] = field(default_factory=dict)


def _parse_voice_config(raw_vc: Any, *, strict_mode: bool) -> Dict[str, Any]:
    if raw_vc is None:
        vc: Dict[str, Any] = {}
    elif isinstance(raw_vc, str):
        parsed = json.loads(raw_vc or "{}")
        if not isinstance(parsed, dict):
            raise AgentConfigurationError("Agent voice_config must decode to a JSON object.")
        vc = parsed
    elif isinstance(raw_vc, dict):
        vc = dict(raw_vc)
    else:
        raise AgentConfigurationError("Agent voice_config must be a mapping or JSON object.")

    if strict_mode:
        for key in ("stt_provider", "tts_provider"):
            val = str(vc.get(key) or "").strip().lower()
            if val == "mock":
                raise AgentConfigurationError(f"Agent voice_config '{key}=mock' is prohibited in strict mode.")
    return vc


def resolve_authorized_agent_config(
    *,
    tenant_id: str,
    agent_id: str,
    model_repo: Optional[Any],
    model_manager: Optional[Any] = None,
    strict_mode: bool = False,
    require_voice_certified: bool = True,
    agent_record: Optional[Dict[str, Any]] = None,
    model_configs: Optional[List[Dict[str, Any]]] = None,
) -> AuthorizedAgentConfig:
    """
    Fetches and strictly validates agent configuration scoped exclusively by `tenant_id`.
    Never falls back to a default model_id, default credential_mode, or mock provider.
    When `agent_record` / `model_configs` are supplied (e.g. from a row-locked transaction),
    validates those authoritative records directly without opening a second connection.
    """
    clean_tenant = (tenant_id or "").strip()
    clean_agent = (agent_id or "").strip()
    if not clean_tenant:
        raise AgentConfigurationError("Authenticated tenant_id is required to resolve agent configuration.")
    if not clean_agent:
        raise AgentConfigurationError("agent_id is required to resolve agent configuration.")
    if agent_record is None and (model_repo is None or not hasattr(model_repo, "get_agent")):
        raise AgentConfigurationError(
            f"Authoritative agent repository unavailable for tenant '{clean_tenant}'."
        )

    agent = agent_record if agent_record is not None else model_repo.get_agent(clean_tenant, clean_agent)
    if agent is None:
        raise AgentConfigurationError(
            f"Agent '{clean_agent}' is not registered for authenticated tenant '{clean_tenant}'."
        )

    record_tenant = str(agent.get("tenant_id") or clean_tenant).strip()
    if record_tenant != clean_tenant:
        raise AgentConfigurationError(
            f"Cross-tenant agent mismatch: requested '{clean_tenant}', record belongs to '{record_tenant}'."
        )

    if bool(agent.get("revoked", False)):
        raise AgentConfigurationError(
            f"Agent '{clean_agent}' is revoked for tenant '{clean_tenant}'."
        )

    enabled = bool(agent.get("enabled", True))
    if not enabled:
        raise AgentConfigurationError(
            f"Agent '{clean_agent}' is disabled for tenant '{clean_tenant}'."
        )

    model_id = str(agent.get("model_id") or "").strip()
    if not model_id:
        raise AgentConfigurationError(
            f"Agent '{clean_agent}' (tenant '{clean_tenant}') is missing required model_id configuration."
        )

    cred_mode = str(agent.get("credential_mode") or "").strip().upper()
    if cred_mode not in ("CENTRAL", "TENANT"):
        raise AgentConfigurationError(
            f"Agent '{clean_agent}' (tenant '{clean_tenant}') lacks a valid credential_mode ('CENTRAL' or 'TENANT')."
        )

    if model_configs is not None or (model_repo is not None and hasattr(model_repo, "list_model_configs")):
        tenant_cfgs = model_configs if model_configs is not None else (model_repo.list_model_configs(clean_tenant) or [])
        matching = next((c for c in tenant_cfgs if c.get("model_id") == model_id), None)
        if matching is not None:
            if not bool(matching.get("enabled", True)):
                raise AgentConfigurationError(
                    f"Configured model '{model_id}' is disabled for tenant '{clean_tenant}'."
                )
            cfg_mode = str(matching.get("credential_mode") or "").strip().upper()
            if cfg_mode and cfg_mode != cred_mode:
                raise AgentConfigurationError(
                    f"Agent '{clean_agent}' credential_mode '{cred_mode}' conflicts with tenant model config '{cfg_mode}'."
                )

    if model_manager is not None:
        catalog = getattr(model_manager, "catalog", {})
        if model_id not in catalog:
            raise AgentConfigurationError(
                f"Configured model '{model_id}' for agent '{clean_agent}' is not registered in ModelManager."
            )
        model_meta = catalog[model_id]
        if strict_mode and getattr(getattr(model_meta, "provider", None), "value", None) == "mock":
            raise AgentConfigurationError(
                f"Mock model '{model_id}' is prohibited for agent '{clean_agent}' in strict mode."
            )
        if strict_mode and require_voice_certified and not getattr(model_meta, "is_voice_certified", True):
            raise AgentConfigurationError(
                f"Model '{model_id}' for agent '{clean_agent}' is not voice-certified for strict voice execution."
            )

        allowlists = getattr(model_manager, "tenant_allowlists", {}) or {}
        if clean_tenant in allowlists and model_id not in allowlists[clean_tenant]:
            raise AgentConfigurationError(
                f"Model '{model_id}' is not permitted by allowlist for tenant '{clean_tenant}'."
            )

        allowed_modes_map = getattr(model_manager, "tenant_allowed_credential_modes", {}) or {}
        if clean_tenant in allowed_modes_map and cred_mode not in allowed_modes_map[clean_tenant]:
            raise AgentConfigurationError(
                f"Credential mode '{cred_mode}' is not permitted for tenant '{clean_tenant}'."
            )

    voice_cfg = _parse_voice_config(agent.get("voice_config"), strict_mode=strict_mode)
    prompt = str(agent.get("system_prompt") or "").strip() or "You are a helpful, secure Nexus AI voice assistant."

    raw_tools = agent.get("enabled_tools", voice_cfg.get("enabled_tools"))
    parsed_tools: Optional[Tuple[str, ...]] = None
    if raw_tools is not None:
        if not isinstance(raw_tools, (list, tuple, set)):
            raise AgentConfigurationError("Agent enabled_tools must be a sequence of tool names.")
        parsed_tools = tuple(str(t).strip() for t in raw_tools if str(t).strip())

    raw_servers = agent.get("mcp_servers", voice_cfg.get("mcp_servers")) or ()
    parsed_servers = tuple(str(s).strip() for s in raw_servers if str(s).strip())
    raw_workflows = agent.get("n8n_workflows", voice_cfg.get("n8n_workflows")) or ()
    parsed_workflows = tuple(str(w).strip() for w in raw_workflows if str(w).strip())
    raw_n8n_url = agent.get("n8n_webhook_url", voice_cfg.get("n8n_webhook_url"))
    n8n_url = str(raw_n8n_url).strip() if raw_n8n_url else None

    raw_policies = agent.get("n8n_workflow_policies", voice_cfg.get("n8n_workflow_policies"))
    parsed_policies = _parse_n8n_workflow_policies(
        raw_policies,
        expected_tenant_id=clean_tenant,
        expected_agent_id=clean_agent,
    )

    return AuthorizedAgentConfig(
        tenant_id=clean_tenant,
        agent_id=clean_agent,
        name=str(agent.get("name") or clean_agent),
        model_id=model_id,
        credential_mode=cred_mode,
        system_prompt=prompt,
        voice_config=voice_cfg,
        enabled=enabled,
        enabled_tools=parsed_tools,
        mcp_servers=parsed_servers,
        n8n_workflows=parsed_workflows,
        n8n_webhook_url=n8n_url,
        n8n_workflow_policies=parsed_policies,
    )


def _parse_n8n_workflow_policies(
    raw_policies: Any,
    *,
    expected_tenant_id: str,
    expected_agent_id: str,
) -> Dict[str, N8NWorkflowPolicy]:
    if raw_policies is None:
        return {}
    items = []
    if isinstance(raw_policies, dict):
        for k, v in raw_policies.items():
            if isinstance(v, N8NWorkflowPolicy):
                items.append(v)
            elif isinstance(v, dict):
                merged = {"workflow_id": k, **v}
                items.append(merged)
            else:
                raise AgentConfigurationError(f"Invalid n8n_workflow_policies entry for '{k}'.")
    elif isinstance(raw_policies, (list, tuple)):
        items = list(raw_policies)
    else:
        raise AgentConfigurationError("n8n_workflow_policies must be a mapping or sequence of policy objects.")

    policies: Dict[str, N8NWorkflowPolicy] = {}
    for entry in items:
        if isinstance(entry, N8NWorkflowPolicy):
            pol = entry
        elif isinstance(entry, dict):
            pol = N8NWorkflowPolicy(
                workflow_id=str(entry.get("workflow_id") or ""),
                enabled=bool(entry.get("enabled", True)),
                risk_level=str(entry.get("risk_level", "low")),
                requires_human_approval=bool(entry.get("requires_human_approval", False)),
                approval_policy_id=entry.get("approval_policy_id"),
                tenant_id=entry.get("tenant_id"),
                agent_id=entry.get("agent_id"),
                approval_ttl_sec=entry.get("approval_ttl_sec"),
            )
        else:
            raise AgentConfigurationError("Each n8n_workflow_policies entry must be a dict or N8NWorkflowPolicy.")

        if pol.tenant_id is not None and pol.tenant_id != expected_tenant_id:
            raise AgentConfigurationError(
                f"n8n workflow '{pol.workflow_id}' tenant_id '{pol.tenant_id}' mismatches agent tenant '{expected_tenant_id}'."
            )
        if pol.agent_id is not None and pol.agent_id != expected_agent_id:
            raise AgentConfigurationError(
                f"n8n workflow '{pol.workflow_id}' agent_id '{pol.agent_id}' mismatches agent '{expected_agent_id}'."
            )
        policies[pol.workflow_id] = pol
    return policies

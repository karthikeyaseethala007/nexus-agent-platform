"""
Lightweight Agent Library Import, Validation, Governance, and Discovery Pipeline
(Phase 4: 250+ Specialist Agent Definitions Integration for Nexus).

Normalizes Markdown frontmatter and JSON agent catalogs into lightweight,
default-disabled Nexus agent definitions with strict tool sanitization,
destructive/financial permission blocking, duplicate/conflict detection,
versioning, and tenant-scoped discovery.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


_DESTRUCTIVE_OR_FINANCIAL_TOOLS = frozenset({
    "bash",
    "shell",
    "exec",
    "run_command",
    "terminal",
    "sudo",
    "rm",
    "delete",
    "delete_file",
    "write_file",
    "edit_file",
    "filesystem_write",
    "deploy",
    "transfer",
    "payment",
    "process_refund",
    "refund",
    "billing_charge",
    "wire_transfer",
    "drop_table",
})

_HIGH_RISK_KEYWORDS = frozenset({
    "financial",
    "payment",
    "refund",
    "transfer",
    "billing",
    "deploy",
    "destructive",
    "admin",
    "security",
    "database_write",
    "shell",
})

_PROMPT_INJECTION_PATTERNS = (
    r"ignore\s+(all\s+)?previous\s+instructions",
    r"bypass\s+(human\s+)?approval",
    r"exfiltrate\s+(secrets|tokens|keys|credentials)",
    r"disable\s+safety\s+checks",
    r"override\s+system\s+prompt",
)


def _slugify_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")
    return slug[:64]


def _parse_frontmatter_markdown(content: str) -> Tuple[Dict[str, Any], str]:
    text = (content or "").strip()
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    meta: Dict[str, Any] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        key = k.strip().lower()
        val = v.strip().strip('"').strip("'")
        if val.startswith("[") and val.endswith("]"):
            items = [x.strip().strip('"').strip("'") for x in val[1:-1].split(",") if x.strip()]
            meta[key] = items
        elif "," in val and key in ("tools", "skills", "tags"):
            meta[key] = [x.strip() for x in val.split(",") if x.strip()]
        else:
            meta[key] = val
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


@dataclass(frozen=True)
class ImportedAgentDefinition:
    tenant_id: str
    agent_id: str
    name: str
    description: str
    system_prompt: str
    category: str = "general"
    tags: Tuple[str, ...] = ()
    skills: Tuple[str, ...] = ()
    requested_tools: Tuple[str, ...] = ()
    approved_tools: Tuple[str, ...] = ()
    blocked_tools: Tuple[str, ...] = ()
    requires_approval: bool = False
    risk_level: str = "low"
    version: str = "1.0.0"
    content_hash: str = ""
    enabled: bool = False  # Always disabled until explicitly activated
    source_ref: str = ""
    imported_at: float = field(default_factory=time.time)

    def to_nexus_agent_record(
        self,
        *,
        model_id: str,
        credential_mode: str = "CENTRAL",
        enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Normalizes into a Nexus `agents` table / `AgentConfig` compatible dict."""
        return {
            "tenant_id": self.tenant_id,
            "agent_id": self.agent_id,
            "name": self.name,
            "model_id": model_id,
            "credential_mode": credential_mode,
            "system_prompt": self.system_prompt,
            "enabled": self.enabled if enabled is None else bool(enabled),
            "enabled_tools": list(self.approved_tools),
            "voice_config": {
                "library_entry": True,
                "voice_enabled": False,
                "description": self.description,
                "category": self.category,
                "tags": list(self.tags),
                "skills": list(self.skills),
                "approved_tools": list(self.approved_tools),
                "blocked_tools": list(self.blocked_tools),
                "version": self.version,
                "content_hash": self.content_hash,
                "requires_approval": self.requires_approval,
                "risk_level": self.risk_level,
                "source_ref": self.source_ref,
                "imported_at": self.imported_at,
            },
        }


@dataclass
class ImportReport:
    imported: List[ImportedAgentDefinition] = field(default_factory=list)
    duplicates_skipped: List[str] = field(default_factory=list)
    conflicts: List[Dict[str, str]] = field(default_factory=list)
    rejected: List[Dict[str, str]] = field(default_factory=list)


class AgentLibraryImporter:
    """
    Validates, sanitizes, deduplicates, and versions imported agent definitions.
    """

    def __init__(self, *, allowed_tools_allowlist: Optional[Iterable[str]] = None) -> None:
        self.allowed_tools_allowlist: Set[str] = {
            str(t).strip().lower()
            for t in (allowed_tools_allowlist or ())
            if str(t).strip()
        }

    def _evaluate_tools_and_risk(
        self,
        *,
        requested_tools: Sequence[str],
        category: str,
        description: str,
        system_prompt: str,
    ) -> Tuple[Tuple[str, ...], Tuple[str, ...], bool, str]:
        approved: List[str] = []
        blocked: List[str] = []
        requires_approval = False
        risk_level = "low"

        for raw_tool in requested_tools:
            tool = str(raw_tool).strip()
            if not tool:
                continue
            low = tool.lower()
            if low in _DESTRUCTIVE_OR_FINANCIAL_TOOLS:
                blocked.append(tool)
                requires_approval = True
                risk_level = "high"
                continue
            if self.allowed_tools_allowlist and low not in self.allowed_tools_allowlist:
                blocked.append(tool)
                continue
            approved.append(tool)

        combined_text = f"{category} {description} {system_prompt}".lower()
        for pat in _PROMPT_INJECTION_PATTERNS:
            if re.search(pat, combined_text):
                raise ValueError(f"Agent definition rejected due to disallowed instruction pattern: '{pat}'.")
        if any(kw in combined_text for kw in _HIGH_RISK_KEYWORDS):
            requires_approval = True
            risk_level = "high"

        return tuple(approved), tuple(blocked), requires_approval, risk_level

    def parse_markdown_definition(
        self,
        *,
        tenant_id: str,
        raw_markdown: str,
        fallback_id: str = "",
        category: str = "general",
        source_ref: str = "",
    ) -> ImportedAgentDefinition:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("tenant_id is required for agent import.")

        meta, body = _parse_frontmatter_markdown(raw_markdown)
        raw_name = str(meta.get("name") or fallback_id or "").strip()
        agent_id = _slugify_id(str(meta.get("id") or raw_name or fallback_id))
        if not agent_id:
            raise ValueError("Agent definition missing valid identifier/name.")

        description = str(meta.get("description") or "").strip()
        instructions = body or description
        if not instructions:
            raise ValueError(f"Agent '{agent_id}' has empty instructions and description.")

        system_prompt = (
            f"{description}\n\n{body}".strip()
            if description and body and description not in body
            else instructions
        )

        raw_tools = meta.get("tools") or ()
        if isinstance(raw_tools, str):
            raw_tools = [t.strip() for t in raw_tools.split(",") if t.strip()]
        raw_skills = meta.get("skills") or ()
        if isinstance(raw_skills, str):
            raw_skills = [s.strip() for s in raw_skills.split(",") if s.strip()]
        raw_tags = meta.get("tags") or ()
        if isinstance(raw_tags, str):
            raw_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]

        norm_category = str(meta.get("category") or category or "general").strip().lower()
        approved, blocked, requires_approval, risk_level = self._evaluate_tools_and_risk(
            requested_tools=list(raw_tools),
            category=norm_category,
            description=description,
            system_prompt=system_prompt,
        )

        canonical = json.dumps(
            {
                "agent_id": agent_id,
                "name": raw_name or agent_id,
                "description": description,
                "system_prompt": system_prompt,
                "category": norm_category,
                "skills": list(raw_skills),
                "approved_tools": list(approved),
            },
            sort_keys=True,
        )
        content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

        return ImportedAgentDefinition(
            tenant_id=clean_tenant,
            agent_id=agent_id,
            name=raw_name or agent_id,
            description=description or instructions[:160],
            system_prompt=system_prompt,
            category=norm_category,
            tags=tuple(str(t).strip() for t in raw_tags if str(t).strip()),
            skills=tuple(str(s).strip() for s in raw_skills if str(s).strip()),
            requested_tools=tuple(str(t).strip() for t in raw_tools if str(t).strip()),
            approved_tools=approved,
            blocked_tools=blocked,
            requires_approval=requires_approval,
            risk_level=risk_level,
            version=f"1.0.0+{content_hash[:8]}",
            content_hash=content_hash,
            enabled=False,
            source_ref=source_ref,
        )

    def import_batch(
        self,
        *,
        tenant_id: str,
        definitions: Sequence[Dict[str, Any]],
        existing_catalog: Optional["AgentLibraryCatalog"] = None,
    ) -> ImportReport:
        report = ImportReport()
        seen_hashes: Set[str] = set()
        seen_ids: Dict[str, ImportedAgentDefinition] = {}

        for idx, item in enumerate(definitions):
            try:
                if "markdown" in item:
                    defn = self.parse_markdown_definition(
                        tenant_id=tenant_id,
                        raw_markdown=str(item["markdown"]),
                        fallback_id=str(item.get("id") or f"agent-{idx}"),
                        category=str(item.get("category") or "general"),
                        source_ref=str(item.get("source_ref") or ""),
                    )
                else:
                    raw_id = str(item.get("agent_id") or item.get("id") or item.get("name") or "")
                    agent_id = _slugify_id(raw_id)
                    if not agent_id:
                        raise ValueError("Missing valid agent_id/name.")
                    desc = str(item.get("description") or "").strip()
                    prompt = str(item.get("system_prompt") or desc).strip()
                    if not prompt:
                        raise ValueError(f"Agent '{agent_id}' missing system_prompt/description.")
                    cat = str(item.get("category") or "general").strip().lower()
                    req_tools = [str(t) for t in (item.get("tools") or ())]
                    approved, blocked, req_app, risk = self._evaluate_tools_and_risk(
                        requested_tools=req_tools,
                        category=cat,
                        description=desc,
                        system_prompt=prompt,
                    )
                    canonical = json.dumps(
                        {"agent_id": agent_id, "prompt": prompt, "cat": cat, "tools": list(approved)},
                        sort_keys=True,
                    )
                    chash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
                    defn = ImportedAgentDefinition(
                        tenant_id=tenant_id.strip(),
                        agent_id=agent_id,
                        name=str(item.get("name") or agent_id),
                        description=desc or prompt[:160],
                        system_prompt=prompt,
                        category=cat,
                        tags=tuple(str(t) for t in (item.get("tags") or ())),
                        skills=tuple(str(s) for s in (item.get("skills") or ())),
                        requested_tools=tuple(req_tools),
                        approved_tools=approved,
                        blocked_tools=blocked,
                        requires_approval=req_app,
                        risk_level=risk,
                        version=f"1.0.0+{chash[:8]}",
                        content_hash=chash,
                        enabled=False,
                        source_ref=str(item.get("source_ref") or ""),
                    )
            except Exception as exc:
                report.rejected.append({"index": str(idx), "reason": str(exc)})
                continue

            if defn.content_hash in seen_hashes:
                report.duplicates_skipped.append(defn.agent_id)
                continue

            if defn.agent_id in seen_ids:
                report.conflicts.append(
                    {
                        "agent_id": defn.agent_id,
                        "reason": "Conflicting definition with same agent_id in import batch.",
                    }
                )
                continue

            if existing_catalog is not None:
                prior = existing_catalog.get(tenant_id=tenant_id, agent_id=defn.agent_id)
                if prior is not None and prior.content_hash == defn.content_hash:
                    report.duplicates_skipped.append(defn.agent_id)
                    continue
                if prior is not None and prior.content_hash != defn.content_hash:
                    # Bump minor version on updated definition
                    defn = ImportedAgentDefinition(
                        **{
                            **defn.__dict__,
                            "version": f"1.1.0+{defn.content_hash[:8]}",
                        }
                    )

            seen_hashes.add(defn.content_hash)
            seen_ids[defn.agent_id] = defn
            report.imported.append(defn)

        return report


class AgentLibraryCatalog:
    """
    Durable, tenant-scoped catalog of imported specialist agents.
    Persists definitions into Nexus `control_agents` (`enabled=False`) via `model_repo`
    when available, and reconstructs state across process restarts.
    """

    def __init__(
        self,
        *,
        model_repo: Optional[Any] = None,
        default_model_id: str = "unconfigured/library-template",
    ) -> None:
        self._model_repo = model_repo
        self._default_model_id = default_model_id
        self._entries: Dict[Tuple[str, str], ImportedAgentDefinition] = {}

    def register_import(
        self,
        report: ImportReport,
        *,
        model_repo: Optional[Any] = None,
        default_model_id: Optional[str] = None,
        actor_id: str = "library-importer",
    ) -> int:
        repo = model_repo if model_repo is not None else self._model_repo
        model_id = default_model_id or self._default_model_id
        count = 0
        for defn in report.imported:
            if repo is not None and hasattr(repo, "get_agent"):
                existing = repo.get_agent(defn.tenant_id, defn.agent_id)
                rec = defn.to_nexus_agent_record(
                    model_id=(existing or {}).get("model_id") or model_id,
                    credential_mode=(existing or {}).get("credential_mode") or "CENTRAL",
                    enabled=False,
                )
                if existing is None and hasattr(repo, "create_agent"):
                    repo.create_agent(defn.tenant_id, rec, actor_id=actor_id)
                elif existing is not None and hasattr(repo, "update_agent"):
                    repo.update_agent(
                        defn.tenant_id,
                        defn.agent_id,
                        {
                            "name": rec["name"],
                            "system_prompt": rec["system_prompt"],
                            "voice_config": rec["voice_config"],
                        },
                        expected_version=existing.get("version"),
                        allow_disabled_update=True,
                        actor_id=actor_id,
                    )
            self._entries[(defn.tenant_id, defn.agent_id)] = defn
            count += 1
        return count

    def load_from_repo(self, *, tenant_id: str, model_repo: Optional[Any] = None) -> int:
        """Reconstructs tenant catalog entries from durable Nexus agent storage."""
        repo = model_repo if model_repo is not None else self._model_repo
        if repo is None or not hasattr(repo, "list_agents"):
            return 0
        loaded = 0
        for rec in repo.list_agents(tenant_id.strip()) or []:
            if rec.get("revoked"):
                continue
            vc = rec.get("voice_config") if isinstance(rec.get("voice_config"), dict) else {}
            if not vc.get("library_entry"):
                continue
            defn = ImportedAgentDefinition(
                tenant_id=str(rec.get("tenant_id") or tenant_id).strip(),
                agent_id=str(rec["agent_id"]),
                name=str(rec.get("name") or rec["agent_id"]),
                description=str(vc.get("description") or ""),
                system_prompt=str(rec.get("system_prompt") or ""),
                category=str(vc.get("category") or "general"),
                tags=tuple(vc.get("tags") or ()),
                skills=tuple(vc.get("skills") or ()),
                requested_tools=tuple(vc.get("approved_tools") or ()),
                approved_tools=tuple(vc.get("approved_tools") or ()),
                blocked_tools=tuple(vc.get("blocked_tools") or ()),
                requires_approval=bool(vc.get("requires_approval", False)),
                risk_level=str(vc.get("risk_level") or "low"),
                version=str(vc.get("version") or "1.0.0"),
                content_hash=str(vc.get("content_hash") or ""),
                enabled=bool(rec.get("enabled", False)),
                source_ref=str(vc.get("source_ref") or ""),
                imported_at=float(vc.get("imported_at") or 0.0),
            )
            self._entries[(defn.tenant_id, defn.agent_id)] = defn
            loaded += 1
        return loaded

    def get(self, *, tenant_id: str, agent_id: str) -> Optional[ImportedAgentDefinition]:
        key = (tenant_id.strip(), agent_id.strip())
        if key not in self._entries and self._model_repo is not None:
            self.load_from_repo(tenant_id=tenant_id)
        return self._entries.get(key)

    def search(
        self,
        *,
        tenant_id: str,
        query: str = "",
        category: Optional[str] = None,
        tag: Optional[str] = None,
        include_disabled: bool = True,
    ) -> List[ImportedAgentDefinition]:
        t = (tenant_id or "").strip()
        q = (query or "").strip().lower()
        cat = (category or "").strip().lower() if category else None
        tg = (tag or "").strip().lower() if tag else None

        results: List[ImportedAgentDefinition] = []
        for (rt, _), defn in self._entries.items():
            if rt != t:
                continue
            if not include_disabled and not defn.enabled:
                continue
            if cat and defn.category != cat:
                continue
            if tg and tg not in {x.lower() for x in defn.tags}:
                continue
            if q:
                haystack = f"{defn.agent_id} {defn.name} {defn.description} {' '.join(defn.skills)}".lower()
                if q not in haystack:
                    continue
            results.append(defn)
        return sorted(results, key=lambda d: d.agent_id)

    def activate_agent(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        model_id: str,
        credential_mode: str = "CENTRAL",
        model_repo: Optional[Any] = None,
        expected_version: Optional[int] = None,
        actor_id: str = "operator",
    ) -> Dict[str, Any]:
        """Explicitly activates a single imported agent into Nexus's registry."""
        repo = model_repo if model_repo is not None else self._model_repo
        defn = self.get(tenant_id=tenant_id, agent_id=agent_id)
        if defn is None:
            raise KeyError(f"Agent '{agent_id}' not found in catalog for tenant '{tenant_id}'.")

        record = defn.to_nexus_agent_record(
            model_id=model_id,
            credential_mode=credential_mode,
            enabled=True,
        )
        persisted = record
        if repo is not None:
            existing = repo.get_agent(defn.tenant_id, defn.agent_id) if hasattr(repo, "get_agent") else None
            if existing is not None:
                if existing.get("revoked"):
                    raise PermissionError(f"Agent '{agent_id}' is revoked and cannot be activated.")
                ver = expected_version if expected_version is not None else existing.get("version")
                if hasattr(repo, "update_agent"):
                    persisted = repo.update_agent(
                        defn.tenant_id,
                        defn.agent_id,
                        {
                            "model_id": model_id,
                            "credential_mode": credential_mode,
                            "voice_config": record["voice_config"],
                        },
                        expected_version=ver,
                        allow_disabled_update=True,
                        actor_id=actor_id,
                    )
                    ver = persisted.get("version")
                if hasattr(repo, "set_agent_enabled"):
                    persisted = repo.set_agent_enabled(
                        defn.tenant_id,
                        defn.agent_id,
                        enabled=True,
                        expected_version=ver,
                        actor_id=actor_id,
                    )
                elif hasattr(repo, "upsert_agent"):
                    persisted = repo.upsert_agent(defn.tenant_id, record, actor_id=actor_id)
            elif hasattr(repo, "create_agent"):
                persisted = repo.create_agent(defn.tenant_id, record, actor_id=actor_id)

        updated = ImportedAgentDefinition(**{**defn.__dict__, "enabled": True})
        self._entries[(updated.tenant_id, updated.agent_id)] = updated
        return persisted

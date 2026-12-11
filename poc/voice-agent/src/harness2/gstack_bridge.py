"""
Harness 2 <-> gstack Workflow Bridge.

Integrates Garry Tan's gstack specialist engineering workflows with Nexus Harness 2
without replacing Harness 2 orchestration, memory, or safety gates.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from src.harness2.planner import PlannedTask
from src.harness2.safety import SafetyCheckResult

# Default skill discovery paths for Antigravity IDE (workspace) and Antigravity CLI (global)
DEFAULT_IDE_SKILLS_DIR = Path(__file__).resolve().parents[4] / ".agents" / "skills"
DEFAULT_CLI_SKILLS_DIR = Path.home() / ".gemini" / "antigravity-cli" / "skills"

# Core gstack specialist workflow catalog mapped to Harness 2 lifecycle phases
GSTACK_WORKFLOW_CATALOG: Dict[str, Dict[str, object]] = {
    "gstack-office-hours": {
        "phase": "discover",
        "purpose": "Structured product/problem discovery and design doc generation",
        "requires_external_auth": False,
    },
    "gstack-plan-ceo-review": {
        "phase": "plan",
        "purpose": "Founder/product scope & strategy review before implementation",
        "requires_external_auth": False,
    },
    "gstack-plan-eng-review": {
        "phase": "plan",
        "purpose": "Architecture, data flow, failure modes, and test-plan review",
        "requires_external_auth": False,
    },
    "gstack-plan-design-review": {
        "phase": "design",
        "purpose": "Interactive UI/UX plan review and visual/a11y critique",
        "requires_external_auth": False,
    },
    "gstack-autoplan": {
        "phase": "plan",
        "purpose": "Automated multi-perspective plan review pipeline",
        "requires_external_auth": False,
    },
    "gstack-review": {
        "phase": "review",
        "purpose": "Pre-landing diff review for production bugs and security gaps",
        "requires_external_auth": False,
    },
    "gstack-qa-only": {
        "phase": "qa",
        "purpose": "Report-only QA verification with evidence and repro steps",
        "requires_external_auth": False,
    },
    "gstack-qa": {
        "phase": "qa",
        "purpose": "Full test-fix-verify QA loop against running app or test suite",
        "requires_external_auth": False,
    },
    "gstack-test-audit": {
        "phase": "qa",
        "purpose": "Audit test coverage, assertion strength, and regression gaps",
        "requires_external_auth": False,
    },
    "gstack-document-release": {
        "phase": "release",
        "purpose": "Post-change documentation sync and release notes verification",
        "requires_external_auth": False,
    },
    "gstack-ship": {
        "phase": "release",
        "purpose": "Release readiness & PR/push workflow (gated by Nexus local-only policy)",
        "requires_external_auth": True,
    },
    "gstack-retro": {
        "phase": "retro",
        "purpose": "Engineering retrospective and verified outcome synthesis",
        "requires_external_auth": False,
    },
    "gstack-careful": {
        "phase": "safety",
        "purpose": "Advisory guardrails before destructive shell/file operations",
        "requires_external_auth": False,
    },
    "gstack-freeze": {
        "phase": "safety",
        "purpose": "Restrict edits to a specific directory boundary",
        "requires_external_auth": False,
    },
    "gstack-unfreeze": {
        "phase": "safety",
        "purpose": "Lift directory edit boundary set by gstack-freeze",
        "requires_external_auth": False,
    },
    "gstack-guard": {
        "phase": "safety",
        "purpose": "Combined careful + freeze safety mode",
        "requires_external_auth": False,
    },
    "gstack-health": {
        "phase": "qa",
        "purpose": "Code quality and repository health diagnostics",
        "requires_external_auth": False,
    },
    "gstack-upgrade": {
        "phase": "maintenance",
        "purpose": "Upgrade local gstack installation (requires explicit authorization)",
        "requires_external_auth": True,
    },
}

_CATEGORY_TO_WORKFLOWS: Dict[str, List[str]] = {
    "security": ["gstack-review", "gstack-careful", "gstack-guard"],
    "correctness": ["gstack-plan-eng-review", "gstack-review"],
    "testing": ["gstack-qa-only", "gstack-test-audit", "gstack-qa"],
    "documentation": ["gstack-document-release"],
    "infrastructure": ["gstack-health"],
}

_PHASE_TO_WORKFLOWS: Dict[str, List[str]] = {
    "discover": ["gstack-office-hours"],
    "plan": ["gstack-plan-eng-review", "gstack-plan-ceo-review", "gstack-autoplan"],
    "design": ["gstack-plan-design-review"],
    "review": ["gstack-review"],
    "qa": ["gstack-qa-only", "gstack-qa", "gstack-test-audit", "gstack-health"],
    "release": ["gstack-document-release", "gstack-ship"],
    "retro": ["gstack-retro"],
    "safety": ["gstack-careful", "gstack-freeze", "gstack-unfreeze", "gstack-guard"],
}


@dataclass(frozen=True)
class GstackWorkflow:
    """Represents a gstack specialist workflow and its local availability."""

    skill_name: str
    phase: str
    purpose: str
    requires_external_auth: bool
    available_ide: bool
    available_cli: bool
    skill_path: Optional[str] = None


class GstackBridge:
    """Connects Harness 2 task orchestration with installed gstack specialist skills."""

    def __init__(
        self,
        *,
        ide_skills_dir: Optional[Path] = None,
        cli_skills_dir: Optional[Path] = None,
    ) -> None:
        self.ide_skills_dir = ide_skills_dir or DEFAULT_IDE_SKILLS_DIR
        self.cli_skills_dir = cli_skills_dir or DEFAULT_CLI_SKILLS_DIR

    def discover_workflows(self) -> List[GstackWorkflow]:
        """Inspect installed IDE and CLI skill directories without network calls."""
        workflows: List[GstackWorkflow] = []
        for skill_name, meta in GSTACK_WORKFLOW_CATALOG.items():
            ide_skill_md = self.ide_skills_dir / skill_name / "SKILL.md"
            cli_skill_md = self.cli_skills_dir / skill_name / "SKILL.md"
            avail_ide = ide_skill_md.is_file()
            avail_cli = cli_skill_md.is_file()
            resolved_path: Optional[str] = None
            if avail_ide:
                resolved_path = str(ide_skill_md)
            elif avail_cli:
                resolved_path = str(cli_skill_md)
            workflows.append(
                GstackWorkflow(
                    skill_name=skill_name,
                    phase=str(meta["phase"]),
                    purpose=str(meta["purpose"]),
                    requires_external_auth=bool(meta["requires_external_auth"]),
                    available_ide=avail_ide,
                    available_cli=avail_cli,
                    skill_path=resolved_path,
                )
            )
        return workflows

    def recommend_for_task(self, task: PlannedTask) -> List[str]:
        """Return ordered gstack specialist skill names suited to a Harness 2 task."""
        if task.status == "BLOCKED":
            return ["gstack-qa-only", "gstack-health"]
        return list(_CATEGORY_TO_WORKFLOWS.get(task.category, ["gstack-plan-eng-review"]))

    def recommend_for_phase(self, phase: str) -> List[str]:
        """Return ordered gstack specialist skill names for a lifecycle phase."""
        return list(_PHASE_TO_WORKFLOWS.get(phase.strip().lower(), []))

    def check_workflow_gate(
        self,
        skill_name: str,
        *,
        authorized_external: Sequence[str] = (),
    ) -> SafetyCheckResult:
        """Gate gstack workflows that push/ship or require external auth."""
        auth_set = {s.strip() for s in authorized_external}
        violations: List[str] = []
        meta = GSTACK_WORKFLOW_CATALOG.get(skill_name)
        if meta is None:
            violations.append("UNKNOWN_GSTACK_WORKFLOW")
        elif meta["requires_external_auth"] and skill_name not in auth_set:
            if skill_name == "gstack-ship":
                violations.append("GITHUB_PUSH_PROHIBITED")
            else:
                violations.append("EXTERNAL_AUTH_OR_NETWORK_REQUIRED")
        return SafetyCheckResult(
            allowed=len(violations) == 0,
            violations=violations,
            redacted_preview=skill_name,
        )

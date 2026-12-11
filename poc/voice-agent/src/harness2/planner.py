"""
Harness 2 Intelligent Task Planner.

Discovers project tasks from manifest readiness (`src.core.config_recovery`),
gated acceptance (`src.core.external_acceptance`), and engineering memory,
resolves dependencies, prioritizes security/correctness, and selects the next
eligible local task without manual prompting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.core.config_recovery import DEFAULT_MANIFEST_PATH, generate_handoff_report, load_handoff_manifest
from src.core.external_acceptance import AcceptanceStatus, run_acceptance_harness


@dataclass(frozen=True)
class PlannedTask:
    task_id: str
    title: str
    category: str  # security | correctness | testing | infrastructure | documentation
    priority: int  # lower = higher priority (1=critical security, 2=correctness, 3=testing, 4=infra-blocked)
    status: str    # ELIGIBLE | BLOCKED | COMPLETED
    depends_on: List[str] = field(default_factory=list)
    owner: str = "engineering_agent"
    blocker: Optional[str] = None
    rationale: str = ""


class IntelligentTaskPlanner:
    """Dependency-aware, security-prioritized task discovery and selection."""

    def discover_tasks(
        self,
        *,
        env: Optional[Mapping[str, str]] = None,
        manifest_path: Optional[Path] = None,
        completed_ids: Sequence[str] = (),
        extra_tasks: Sequence[PlannedTask] = (),
    ) -> List[PlannedTask]:
        done = set(completed_ids)
        tasks: List[PlannedTask] = []

        # 1. Inspect manifest & readiness (Harness 1 reuse)
        m_path = manifest_path or DEFAULT_MANIFEST_PATH
        if m_path.is_file():
            manifest = load_handoff_manifest(m_path)
            handoff = generate_handoff_report(manifest, check_oci=False)
            if handoff["dimensions"]["manifest_validity"] != "VALID":
                tasks.append(
                    PlannedTask(
                        task_id="H2-SEC-MANIFEST",
                        title="Fix invalid operator handoff manifest fields",
                        category="security",
                        priority=1,
                        status="COMPLETED" if "H2-SEC-MANIFEST" in done else "ELIGIBLE",
                        rationale=f"Invalid fields: {', '.join(handoff['invalid_fields'])}",
                    )
                )
            if handoff["placeholder_fields"] or handoff["missing_fields"]:
                tasks.append(
                    PlannedTask(
                        task_id="EXT-HANDOFF-REFS",
                        title="Obtain real non-secret OCIDs/endpoints from external owners",
                        category="infrastructure",
                        priority=4,
                        status="COMPLETED" if "EXT-HANDOFF-REFS" in done else "BLOCKED",
                        owner="external_owners",
                        blocker=f"{len(handoff['placeholder_fields'])} manifest placeholders unresolved",
                        rationale="Required before Stage 3I.6 live OCI verification.",
                    )
                )

        # 2. Inspect gated external acceptance prerequisites (Harness 1 reuse, zero network calls)
        acc = run_acceptance_harness(env=env, prerequisites_only=True)
        for grp in acc["groups"]:
            tid = f"EXT-ACC-{grp['group'].upper()}"
            if grp["status"] == AcceptanceStatus.BLOCKED.value:
                tasks.append(
                    PlannedTask(
                        task_id=tid,
                        title=f"Run external acceptance group '{grp['group']}'",
                        category="infrastructure",
                        priority=4,
                        status="COMPLETED" if tid in done else "BLOCKED",
                        depends_on=["EXT-HANDOFF-REFS"],
                        owner="operator",
                        blocker=grp["detail"],
                        rationale="Blocked until external prerequisites are supplied.",
                    )
                )
            elif grp["status"] in (AcceptanceStatus.NOT_RUN.value, AcceptanceStatus.FAIL.value):
                tasks.append(
                    PlannedTask(
                        task_id=tid,
                        title=f"Execute eligible acceptance group '{grp['group']}'",
                        category="testing",
                        priority=2,
                        status="COMPLETED" if tid in done else "ELIGIBLE",
                        rationale="All external prerequisites satisfied.",
                    )
                )

        # 3. Local Python 3.12 dependency parity task (eligible locally)
        tasks.append(
            PlannedTask(
                task_id="H2-PY312-DEPS",
                title="Verify Python 3.12 dependency declarations (oci, redis, livekit <2.0.0)",
                category="correctness",
                priority=2,
                status="COMPLETED" if "H2-PY312-DEPS" in done else "ELIGIBLE",
                rationale="Stage 3L.2 identified oci and redis missing from requirements.txt / pyproject.toml.",
            )
        )

        # 4. Offline regression verification task
        tasks.append(
            PlannedTask(
                task_id="H2-OFFLINE-BASELINE",
                title="Verify Nexus offline pytest baseline (237+ passed, 0 failed)",
                category="testing",
                priority=3,
                depends_on=["H2-PY312-DEPS"] if "H2-PY312-DEPS" not in done else [],
                status="COMPLETED" if "H2-OFFLINE-BASELINE" in done else "ELIGIBLE",
                rationale="Preserves Stage 3J.1 / 3L.2 offline verification gate.",
            )
        )

        for t in extra_tasks:
            tasks.append(t)

        return self.prioritize(tasks)

    def prioritize(self, tasks: Sequence[PlannedTask]) -> List[PlannedTask]:
        by_id = {t.task_id: t for t in tasks}
        resolved: List[PlannedTask] = []
        for t in tasks:
            if t.status == "ELIGIBLE":
                unmet = [d for d in t.depends_on if d in by_id and by_id[d].status != "COMPLETED"]
                if unmet:
                    resolved.append(
                        PlannedTask(
                            task_id=t.task_id,
                            title=t.title,
                            category=t.category,
                            priority=t.priority,
                            status="BLOCKED",
                            depends_on=t.depends_on,
                            owner=t.owner,
                            blocker=f"Waiting on dependencies: {', '.join(unmet)}",
                            rationale=t.rationale,
                        )
                    )
                    continue
            resolved.append(t)

        order = {"ELIGIBLE": 0, "BLOCKED": 1, "COMPLETED": 2}
        return sorted(resolved, key=lambda x: (order.get(x.status, 9), x.priority, x.task_id))

    def select_next_task(self, tasks: Sequence[PlannedTask]) -> Optional[PlannedTask]:
        for t in self.prioritize(tasks):
            if t.status == "ELIGIBLE":
                return t
        return None

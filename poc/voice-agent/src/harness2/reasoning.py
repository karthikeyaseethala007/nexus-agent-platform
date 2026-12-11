"""
Harness 2 Engineering Reasoning Engine.

Performs pre-change inspection checks, compares implementation alternatives,
detects architectural inconsistencies, estimates regression risk, and records
decisions into Persistent Engineering Memory.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence

from src.harness2.memory import EngineeringMemoryStore
from src.harness2.safety import SafetyEngine


@dataclass(frozen=True)
class ReasoningAssessment:
    approved: bool
    chosen_approach: str
    alternatives_considered: List[str]
    architectural_warnings: List[str]
    regression_risk: str  # LOW | MEDIUM | HIGH
    rationale: str


class EngineeringReasoningEngine:
    """Structured pre-change reasoning and architectural consistency verifier."""

    def __init__(
        self,
        memory: Optional[EngineeringMemoryStore] = None,
        safety: Optional[SafetyEngine] = None,
    ) -> None:
        self.memory = memory
        self.safety = safety or SafetyEngine()

    def assess_change(
        self,
        *,
        target_files: Sequence[Path | str],
        proposed_content: str,
        chosen_approach: str,
        alternatives: Sequence[str] = (),
        rationale: str = "",
        decision_id: Optional[str] = None,
    ) -> ReasoningAssessment:
        warnings: List[str] = []

        # 1. Verify target files exist before modifying (inspect-before-edit discipline)
        missing_targets = [str(p) for p in target_files if not Path(p).exists()]
        if missing_targets:
            warnings.append(f"Target file(s) not found on disk: {', '.join(missing_targets)}")

        # 2. Check security / architectural invariants
        sec = self.safety.check_code_change(proposed_content)
        if not sec.allowed:
            warnings.extend([f"Security/Architecture violation: {v}" for v in sec.violations])

        # 3. Estimate regression risk from number of core files touched
        core_touches = sum(1 for p in target_files if "src/core/" in str(p) or "src/web/" in str(p))
        if core_touches >= 3:
            risk = "HIGH"
        elif core_touches >= 1:
            risk = "MEDIUM"
        else:
            risk = "LOW"

        approved = len(warnings) == 0
        if approved and self.memory is not None and decision_id:
            self.memory.record_decision(
                decision_id=decision_id,
                summary=chosen_approach,
                rationale=rationale or f"Risk={risk}; verified against {len(target_files)} target file(s).",
            )

        return ReasoningAssessment(
            approved=approved,
            chosen_approach=chosen_approach,
            alternatives_considered=list(alternatives),
            architectural_warnings=warnings,
            regression_risk=risk,
            rationale=rationale,
        )

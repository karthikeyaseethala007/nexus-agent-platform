"""
Harness 2 Agent Self-Improvement Engine.

Implements the versioned, reversible 10-step improvement loop:
OBSERVE -> ANALYZE -> IDENTIFY WEAKNESS -> PROPOSE -> IMPLEMENT ->
EVALUATE -> REGRESSION TEST -> APPROVE -> RECORD -> REPEAT.

Never weakens security controls, assertions, or baseline reliability;
supports deterministic rollback to the previous known-good snapshot.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.harness2.evaluator import ContinuousEvaluator, EvaluationReport
from src.harness2.memory import EngineeringMemoryStore
from src.harness2.regression import RegressionReport
from src.harness2.safety import SafetyCheckResult, SafetyEngine

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / ".harness2_policy.json"


@dataclass(frozen=True)
class ImprovementProposal:
    proposal_id: str
    weakness: str
    rationale: str
    changes: Dict[str, Any]
    proposed_content_preview: str = ""


@dataclass(frozen=True)
class ImprovementRecord:
    proposal_id: str
    status: str  # APPROVED | REJECTED | ROLLED_BACK
    version: int
    reason: str
    evaluation: Optional[EvaluationReport] = None


class SelfImprovementEngine:
    """Versioned, gated self-improvement controller with rollback."""

    def __init__(
        self,
        *,
        memory: Optional[EngineeringMemoryStore] = None,
        config_path: Optional[Path | str] = None,
        safety: Optional[SafetyEngine] = None,
        evaluator: Optional[ContinuousEvaluator] = None,
    ) -> None:
        self.memory = memory or EngineeringMemoryStore()
        self.config_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
        self.safety = safety or SafetyEngine()
        self.evaluator = evaluator or ContinuousEvaluator()
        self._state = self._load_policy()

    def _load_policy(self) -> Dict[str, Any]:
        if self.config_path.exists():
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "current" in data:
                    return data
            except Exception:
                pass
        return {
            "version": 1,
            "current": {
                "inspect_before_edit": True,
                "targeted_tests_first": True,
                "require_redaction": True,
                "max_delegation_depth": 3,
                "strict_security_gates": True,
            },
            "history": [],
        }

    def _save_policy(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        tmp.replace(self.config_path)

    @property
    def current_policy(self) -> Dict[str, Any]:
        return dict(self._state["current"])

    @property
    def version(self) -> int:
        return int(self._state["version"])

    def run_cycle(
        self,
        proposal: ImprovementProposal,
        *,
        run_regression_fn: Callable[[], RegressionReport],
        has_new_tests: bool = True,
        files_changed_count: int = 1,
    ) -> ImprovementRecord:
        # 1. Safety & Security Gate (cannot weaken core security controls)
        if proposal.changes.get("strict_security_gates") is False or proposal.changes.get("require_redaction") is False:
            return ImprovementRecord(
                proposal_id=proposal.proposal_id,
                status="REJECTED",
                version=self.version,
                reason="Security invariant violation: cannot disable strict_security_gates or require_redaction.",
            )

        safety_res: SafetyCheckResult = self.safety.check_code_change(
            proposal.proposed_content_preview or json.dumps(proposal.changes)
        )
        if not safety_res.allowed:
            return ImprovementRecord(
                proposal_id=proposal.proposal_id,
                status="REJECTED",
                version=self.version,
                reason=f"Safety gate rejected proposal: {', '.join(safety_res.violations)}",
            )

        # 2. Save known-good snapshot before applying candidate improvement
        prev_policy = dict(self._state["current"])
        prev_version = int(self._state["version"])
        prev_mem = self.memory.snapshot()

        # 3. Implement candidate change in-memory & run evaluation + regression
        self._state["current"] = {**prev_policy, **proposal.changes}
        regression = run_regression_fn()
        evaluation = self.evaluator.evaluate(
            regression=regression,
            safety=safety_res,
            has_new_tests=has_new_tests,
            files_changed_count=files_changed_count,
            architecture_warnings=0,
        )

        # 4. Approve only if evaluation & regression pass; otherwise roll back automatically
        if not evaluation.passed or not regression.ok:
            self._state["current"] = prev_policy
            self._state["version"] = prev_version
            self.memory.restore(prev_mem)
            return ImprovementRecord(
                proposal_id=proposal.proposal_id,
                status="REJECTED",
                version=prev_version,
                reason=f"Regression/evaluation failed; rolled back to v{prev_version}. Regressions: {'; '.join(regression.regressions)}",
                evaluation=evaluation,
            )

        new_version = prev_version + 1
        self._state["history"].append(
            {
                "version": prev_version,
                "policy": prev_policy,
                "proposal_id": proposal.proposal_id,
                "weakness": proposal.weakness,
                "rationale": proposal.rationale,
                "timestamp": time.time(),
            }
        )
        self._state["version"] = new_version
        self._save_policy()
        self.memory.record_decision(
            decision_id=proposal.proposal_id,
            summary=f"Promoted improvement v{new_version}: {proposal.weakness}",
            rationale=proposal.rationale,
        )
        return ImprovementRecord(
            proposal_id=proposal.proposal_id,
            status="APPROVED",
            version=new_version,
            reason=f"Promoted to v{new_version} with verified evaluation PASS.",
            evaluation=evaluation,
        )

    def rollback(self) -> ImprovementRecord:
        history = self._state.get("history") or []
        if not history:
            return ImprovementRecord(
                proposal_id="rollback",
                status="REJECTED",
                version=self.version,
                reason="No previous known-good version in history.",
            )
        last = history.pop()
        self._state["current"] = dict(last["policy"])
        self._state["version"] = int(last["version"])
        self._save_policy()
        return ImprovementRecord(
            proposal_id=last.get("proposal_id", "rollback"),
            status="ROLLED_BACK",
            version=self.version,
            reason=f"Rolled back to known-good v{self.version}.",
        )

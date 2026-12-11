"""
Harness 2 Continuous Evaluation Engine.

Evaluates completed tasks across 8 verifiable engineering dimensions without
fabricating scores.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict

from src.harness2.regression import RegressionReport
from src.harness2.safety import SafetyCheckResult


@dataclass(frozen=True)
class EvaluationReport:
    passed: bool
    dimensions: Dict[str, str]  # PASS | WARN | FAIL
    score_ratio: float
    summary: str


class ContinuousEvaluator:
    """Produces evidence-backed 8-dimension evaluations for completed tasks."""

    DIMENSIONS = (
        "functional_correctness",
        "test_coverage",
        "regression_risk",
        "security",
        "code_quality",
        "architectural_consistency",
        "performance",
        "maintainability",
    )

    def evaluate(
        self,
        *,
        regression: RegressionReport,
        safety: SafetyCheckResult,
        has_new_tests: bool,
        files_changed_count: int,
        architecture_warnings: int = 0,
    ) -> EvaluationReport:
        dims: Dict[str, str] = {
            "functional_correctness": "PASS" if regression.exit_code == 0 else "FAIL",
            "test_coverage": "PASS" if has_new_tests else "WARN",
            "regression_risk": "PASS" if regression.ok else "FAIL",
            "security": "PASS" if safety.allowed else "FAIL",
            "code_quality": "PASS" if files_changed_count <= 10 else "WARN",
            "architectural_consistency": "PASS" if architecture_warnings == 0 else "FAIL",
            "performance": "PASS" if regression.current.errors == 0 else "FAIL",
            "maintainability": "PASS" if (has_new_tests and architecture_warnings == 0) else "WARN",
        }
        pass_count = sum(1 for v in dims.values() if v == "PASS")
        has_fail = any(v == "FAIL" for v in dims.values())
        score_ratio = round(pass_count / len(self.DIMENSIONS), 3)
        overall = not has_fail
        return EvaluationReport(
            passed=overall,
            dimensions=dims,
            score_ratio=score_ratio,
            summary=f"Evaluation {'PASSED' if overall else 'FAILED'} ({pass_count}/{len(self.DIMENSIONS)} PASS, ratio={score_ratio}).",
        )

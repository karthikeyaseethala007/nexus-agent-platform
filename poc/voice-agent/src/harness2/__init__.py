"""
Nexus Harness 2 — Autonomous Agent Intelligence, Evaluation & Self-Improvement Framework.

Integrates with Harness 1 (`src.core.external_acceptance` and `src.core.config_recovery`)
without duplicating existing acceptance or configuration recovery logic.
"""

from src.harness2.debugger import AutonomousDebugger, DiagnosisResult
from src.harness2.evaluator import ContinuousEvaluator, EvaluationReport
from src.harness2.gstack_bridge import GstackBridge, GstackWorkflow
from src.harness2.improver import ImprovementProposal, ImprovementRecord, SelfImprovementEngine
from src.harness2.memory import EngineeringMemoryStore
from src.harness2.planner import IntelligentTaskPlanner, PlannedTask
from src.harness2.reasoning import EngineeringReasoningEngine, ReasoningAssessment
from src.harness2.regression import BaselineSnapshot, RegressionChecker, RegressionReport
from src.harness2.safety import SafetyCheckResult, SafetyEngine

__all__ = [
    "AutonomousDebugger",
    "BaselineSnapshot",
    "ContinuousEvaluator",
    "DiagnosisResult",
    "EngineeringMemoryStore",
    "EngineeringReasoningEngine",
    "EvaluationReport",
    "GstackBridge",
    "GstackWorkflow",
    "ImprovementProposal",
    "ImprovementRecord",
    "IntelligentTaskPlanner",
    "PlannedTask",
    "ReasoningAssessment",
    "RegressionChecker",
    "RegressionReport",
    "SafetyCheckResult",
    "SafetyEngine",
    "SelfImprovementEngine",
]

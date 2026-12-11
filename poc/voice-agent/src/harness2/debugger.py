"""
Harness 2 Autonomous Debugging Engine.

Captures test failures and exceptions, classifies root causes, checks memory for
known fixes, recommends targeted remediation, and escalates external blockers
rather than inventing workarounds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

from src.core.config_recovery import redact_secret_text
from src.harness2.memory import EngineeringMemoryStore


@dataclass(frozen=True)
class DiagnosisResult:
    category: str          # MISSING_DEPENDENCY | IMPORT_SYMBOL_MISMATCH | EXTERNAL_INFRA_BLOCKER | ASSERTION_FAILURE | SECURITY_VIOLATION | UNKNOWN
    escalate_external: bool
    root_cause: str
    recommended_action: str
    matched_files: List[str]
    prior_fix_hint: Optional[str] = None


class AutonomousDebugger:
    """Deterministic failure classifier and root-cause tracer."""

    def __init__(self, memory: Optional[EngineeringMemoryStore] = None) -> None:
        self.memory = memory

    def diagnose(self, failure_output: str) -> DiagnosisResult:
        safe_out = redact_secret_text(failure_output)
        files = sorted(set(re.findall(r"([A-Za-z0-9_./\-]+\.py)(?::\d+)?", safe_out)))

        prior_hint: Optional[str] = None
        if self.memory is not None:
            for item in reversed(self.memory._state.get("errors_and_fixes", [])):
                sig = item.get("signature", "")
                if sig and sig in safe_out:
                    prior_hint = item.get("fix")
                    break

        if "ModuleNotFoundError" in safe_out or "No module named" in safe_out or "not installed" in safe_out:
            return DiagnosisResult(
                category="MISSING_DEPENDENCY",
                escalate_external=False,
                root_cause="Required Python package is missing from the active environment.",
                recommended_action="Verify declared dependencies in requirements.txt / pyproject.toml (install only with authorization).",
                matched_files=files,
                prior_fix_hint=prior_hint,
            )

        if re.search(r"Connection refused|OperationalError|OCI auth mode|AuthenticationInfrastructureError", safe_out, re.IGNORECASE):
            return DiagnosisResult(
                category="EXTERNAL_INFRA_BLOCKER",
                escalate_external=True,
                root_cause="External infrastructure (PostgreSQL, Redis, OCI, OIDC, or LiveKit) is unreachable or unconfigured.",
                recommended_action="Escalate to responsible infrastructure owner; do not invent fallback credentials or mocks.",
                matched_files=files,
                prior_fix_hint=prior_hint,
            )

        if "ImportError: cannot import name" in safe_out:
            return DiagnosisResult(
                category="IMPORT_SYMBOL_MISMATCH",
                escalate_external=False,
                root_cause="Incompatible package version or missing symbol import.",
                recommended_action="Inspect version constraints in requirements.txt / pyproject.toml and align with verified .venv versions.",
                matched_files=files,
                prior_fix_hint=prior_hint,
            )

        if "SAFETY ABORT" in safe_out or "Security violation" in safe_out or "CRITICAL SECURITY" in safe_out:
            return DiagnosisResult(
                category="SECURITY_VIOLATION",
                escalate_external=False,
                root_cause="Operation violated DB isolation, KMS, OIDC, or runtime role-separation guardrails.",
                recommended_action="Fix configuration or caller to respect security boundaries; never weaken the guard.",
                matched_files=files,
                prior_fix_hint=prior_hint,
            )

        if "AssertionError" in safe_out or "FAILED " in safe_out:
            return DiagnosisResult(
                category="ASSERTION_FAILURE",
                escalate_external=False,
                root_cause="Behavioral assertion failed in targeted code or test.",
                recommended_action="Inspect failing function and call site, apply minimal fix, retest failure, then run full regression.",
                matched_files=files,
                prior_fix_hint=prior_hint,
            )

        return DiagnosisResult(
            category="UNKNOWN",
            escalate_external=False,
            root_cause="Unclassified failure output.",
            recommended_action="Inspect full stack trace and affected modules manually.",
            matched_files=files,
            prior_fix_hint=prior_hint,
        )

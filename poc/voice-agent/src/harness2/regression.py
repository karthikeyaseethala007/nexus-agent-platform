"""
Harness 2 Quality & Regression Intelligence.

Maintains known-good test baselines, runs targeted tests before broad suites,
detects newly introduced failures or weakened/skipped assertions, and parses
pytest output deterministically.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

from src.core.config_recovery import redact_secret_text

_SUMMARY_RE = re.compile(
    r"(?:(?P<failed>\d+)\s+failed)?(?:,\s*)?(?:(?P<passed>\d+)\s+passed)?(?:,\s*)?(?:(?P<skipped>\d+)\s+skipped)?(?:,\s*)?(?:(?P<errors>\d+)\s+errors?)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BaselineSnapshot:
    passed: int
    failed: int
    skipped: int
    errors: int = 0


@dataclass(frozen=True)
class RegressionReport:
    ok: bool
    current: BaselineSnapshot
    baseline: BaselineSnapshot
    regressions: List[str]
    output_tail: str
    exit_code: int


def parse_pytest_summary(output: str) -> BaselineSnapshot:
    passed = failed = skipped = errors = 0
    for line in reversed(output.splitlines()):
        if any(tok in line for tok in (" passed", " failed", " skipped", " error")):
            m_p = re.search(r"(\d+)\s+passed", line)
            m_f = re.search(r"(\d+)\s+failed", line)
            m_s = re.search(r"(\d+)\s+skipped", line)
            m_e = re.search(r"(\d+)\s+errors?", line)
            if m_p or m_f or m_s or m_e:
                passed = int(m_p.group(1)) if m_p else 0
                failed = int(m_f.group(1)) if m_f else 0
                skipped = int(m_s.group(1)) if m_s else 0
                errors = int(m_e.group(1)) if m_e else 0
                break
    return BaselineSnapshot(passed=passed, failed=failed, skipped=skipped, errors=errors)


class RegressionChecker:
    """Compares test runs against a known-good baseline and prevents silent regressions."""

    def __init__(self, baseline: Optional[BaselineSnapshot] = None) -> None:
        self.baseline = baseline or BaselineSnapshot(passed=237, failed=0, skipped=7, errors=0)

    def compare(self, current: BaselineSnapshot) -> List[str]:
        regressions: List[str] = []
        if current.failed > self.baseline.failed:
            regressions.append(f"New failures introduced: {current.failed} > baseline {self.baseline.failed}")
        if current.errors > self.baseline.errors:
            regressions.append(f"Collection/runtime errors introduced: {current.errors} > baseline {self.baseline.errors}")
        if current.passed < self.baseline.passed:
            regressions.append(f"Passing test count dropped: {current.passed} < baseline {self.baseline.passed}")
        if current.skipped > self.baseline.skipped:
            regressions.append(f"Skipped test count increased (possible weakened/skipped tests): {current.skipped} > baseline {self.baseline.skipped}")
        return regressions

    def run_pytest(
        self,
        targets: Sequence[str],
        *,
        cwd: Path,
        extra_args: Sequence[str] = ("-q", "--tb=short"),
        compare_to_baseline: bool = True,
    ) -> RegressionReport:
        cmd = [sys.executable, "-m", "pytest", *targets, *extra_args]
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=180, check=False)
        combined = redact_secret_text((proc.stdout or "") + "\n" + (proc.stderr or ""))
        current = parse_pytest_summary(combined)
        regressions = self.compare(current) if compare_to_baseline else []
        if proc.returncode != 0 and not regressions:
            regressions.append(f"pytest exited with non-zero code {proc.returncode}")
        tail = "\n".join(line for line in combined.splitlines() if line.strip())[-1200:]
        return RegressionReport(
            ok=(proc.returncode == 0 and len(regressions) == 0),
            current=current,
            baseline=self.baseline,
            regressions=regressions,
            output_tail=tail,
            exit_code=proc.returncode,
        )

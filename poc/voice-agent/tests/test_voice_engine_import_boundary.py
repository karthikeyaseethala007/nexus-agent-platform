"""Import-boundary and compatibility regression tests for Phase 1 voice consolidation."""

from __future__ import annotations

import ast
import subprocess
import sys
import warnings
from pathlib import Path

import pytest


POC_ROOT = Path(__file__).resolve().parent.parent
CANONICAL_PACKAGE_DIRS = (
    POC_ROOT / "src" / "core",
    POC_ROOT / "src" / "speech",
    POC_ROOT / "src" / "telephony",
    POC_ROOT / "src" / "web",
    POC_ROOT / "src" / "tools",
    POC_ROOT / "src" / "harness2",
)


def _find_voice_engine_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "src.voice_engine" or alias.name.startswith("src.voice_engine."):
                    violations.append(f"{py_file.relative_to(POC_ROOT)}:{node.lineno} import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "src.voice_engine" or module.startswith("src.voice_engine."):
                violations.append(f"{py_file.relative_to(POC_ROOT)}:{node.lineno} from {module} import ...")
    return violations


def test_canonical_modules_do_not_import_voice_engine_ast() -> None:
    violations: list[str] = []
    for pkg_dir in CANONICAL_PACKAGE_DIRS:
        if not pkg_dir.exists():
            continue
        for py_file in sorted(pkg_dir.rglob("*.py")):
            violations.extend(_find_voice_engine_imports(py_file))
    assert not violations, "Canonical packages must not import src.voice_engine:\n" + "\n".join(violations)


def test_canonical_runtime_imports_leave_voice_engine_unloaded_subprocess() -> None:
    script = (
        "import sys; "
        "import src.core.config_schema, src.core.model_manager, src.core.livekit_worker, "
        "src.speech.factory, src.web.server; "
        "leaked = sorted(m for m in sys.modules if m == 'src.voice_engine' or m.startswith('src.voice_engine.')); "
        "assert not leaked, f'Unexpected voice_engine modules loaded: {leaked}'"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", script],
        cwd=str(POC_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_relocated_shims_resolve_with_identity_and_zero_deprecation_warning() -> None:
    script = (
        "import sys; "
        "from src.core.transport import TransportMode as CoreTM; "
        "from src.core.openrouter_accounting import OpenRouterBudgetPolicy as CoreOR; "
        "from src.core.qualification_guardrails import SandboxGuardrailController as CoreQG; "
        "from src.voice_engine import TransportMode as InitTM; "
        "from src.voice_engine.contracts import TransportMode as ContractsTM; "
        "from src.voice_engine.openrouter_accounting import OpenRouterBudgetPolicy as ShimOR; "
        "from src.voice_engine.qualification_guardrails import SandboxGuardrailController as ShimQG; "
        "assert CoreTM is InitTM is ContractsTM; "
        "assert CoreOR is ShimOR; "
        "assert CoreQG is ShimQG; "
        "assert 'src.voice_engine.livekit_worker_integration' not in sys.modules; "
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", script],
        cwd=str(POC_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_legacy_voice_engine_export_emits_deprecation_warning() -> None:
    import src.voice_engine as ve

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cls = ve.AudioStreamingPipeline
        assert cls is not None
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)

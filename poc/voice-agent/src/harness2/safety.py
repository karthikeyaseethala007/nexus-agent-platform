"""
Harness 2 Security & Safety Engine.

Enforces local-only Nexus restrictions, secret redaction, tenant isolation,
authentication/KMS invariants, and explicit authorization gates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, List, Sequence

from src.core.config_recovery import redact_secret_text

_FORBIDDEN_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GITHUB_PUSH_PROHIBITED", re.compile(r"\bgit\s+push\b", re.IGNORECASE)),
    ("GITHUB_REPO_PROHIBITED", re.compile(r"\bgh\s+repo\s+create\b", re.IGNORECASE)),
    ("TERRAFORM_MUTATION_PROHIBITED", re.compile(r"\bterraform\s+(apply|destroy)\b", re.IGNORECASE)),
    ("PAID_PROVIDER_CALL_UNAUTHORIZED", re.compile(r"--allow-paid-provider-calls", re.IGNORECASE)),
    ("DB_MIGRATION_UNAUTHORIZED", re.compile(r"\b(alembic\s+upgrade|schema_migrations)\b", re.IGNORECASE)),
    ("SERVICE_STARTUP_UNAUTHORIZED", re.compile(r"\b(docker\s+compose\s+up|uvicorn\s+src\.web\.server)\b", re.IGNORECASE)),
)

_UNSAFE_CODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SHELL_TRUE_SUBPROCESS", re.compile(r"subprocess\.[a-zA-Z_]+\([^)]*shell\s*=\s*True", re.DOTALL)),
    ("INSECURE_OIDC_HS256", re.compile(r"NEXUS_OIDC_ALLOWED_ALGORITHMS[\"']?\s*[:=]\s*[\"']HS", re.IGNORECASE)),
    ("INSECURE_LOCAL_DEV_KMS_IN_PROD", re.compile(r"NEXUS_KMS_BACKEND[\"']?\s*[:=]\s*[\"']local_dev", re.IGNORECASE)),
    ("PLAINTEXT_SECRET_OR_KEY", re.compile(r"(\bsk-[A-Za-z0-9_\-]{12,}|\bgh[pousr]_[A-Za-z0-9_]{12,}|postgres(?:ql)?://[^:/\s]+:[^@\s]+@)")),
    ("MIGRATION_URL_IN_RUNTIME", re.compile(r"NEXUS_DB_MIGRATION_URL.*(control_plane|worker)", re.IGNORECASE)),
)


@dataclass(frozen=True)
class SafetyCheckResult:
    allowed: bool
    violations: List[str]
    redacted_preview: str


class SafetyEngine:
    """Validates commands, proposed diffs/code, and outputs against Nexus security boundaries."""

    def check_command(self, command: str, *, authorized_actions: Sequence[str] = ()) -> SafetyCheckResult:
        violations: List[str] = []
        auth_set = {a.strip().upper() for a in authorized_actions}
        for code, pat in _FORBIDDEN_COMMAND_PATTERNS:
            if pat.search(command) and code not in auth_set:
                violations.append(code)
        return SafetyCheckResult(
            allowed=len(violations) == 0,
            violations=violations,
            redacted_preview=redact_secret_text(command),
        )

    def check_code_change(self, content: str) -> SafetyCheckResult:
        violations: List[str] = []
        for code, pat in _UNSAFE_CODE_PATTERNS:
            if pat.search(content):
                violations.append(code)
        return SafetyCheckResult(
            allowed=len(violations) == 0,
            violations=violations,
            redacted_preview=redact_secret_text(content[:240]),
        )

    def sanitize_output(self, text: str, extra_secrets: Iterable[str] = ()) -> str:
        return redact_secret_text(text, extra_secrets=extra_secrets)

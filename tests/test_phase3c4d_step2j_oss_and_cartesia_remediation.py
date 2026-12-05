"""
Phase 3C.4D Step 2J – Open-Source Remediation & Cartesia Configuration Tests
===========================================================================
Offline verification of:
- Cartesia Startup pricing reconciliation (no guessed subscription/credit constants)
- Separation of subscription fee, included credits, overage rate, and account balance
- Fail-closed behavior when overage rate or account balance is unknown
- OSS remediation checks (SECURITY.md, CONTRIBUTING.md, README.md, .gitignore, deps)
"""
from __future__ import annotations

from pathlib import Path
import tomllib

import pytest

from src.voice_engine.qualification_guardrails import (
    CARTESIA_CREDITS_PER_CHAR,
    CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION,
    CARTESIA_DEFAULT_MAX_CHARS_PER_TURN,
    CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION,
    CARTESIA_PLAN_METADATA_STATUS,
    CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS,
    CARTESIA_STARTUP_INCLUDED_CREDITS,
    CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD,
    CARTESIA_STARTUP_PLAN_NAME,
    CartesiaCreditBudgetConfig,
    CartesiaSessionCreditTracker,
    GuardrailErrorCode,
    QualificationGuardrailError,
    TransportMode,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_cartesia_unverified_startup_constants_are_none_not_guessed():
    """Conflicting $45/$49 and 1M/1.25M figures are not hardcoded as immutable facts."""
    assert CARTESIA_STARTUP_PLAN_NAME == "STARTUP"
    assert CARTESIA_PLAN_METADATA_STATUS == "UNKNOWN"
    assert CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD is None
    assert CARTESIA_STARTUP_INCLUDED_CREDITS is None
    assert CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS is None
    assert CARTESIA_CREDITS_PER_CHAR == 1
    assert CARTESIA_DEFAULT_MAX_CHARS_PER_TURN == 4096
    assert CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION == 81920
    assert CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION == 20


def test_cartesia_config_separates_plan_metadata_and_excludes_subscription_from_variable_cost():
    """Monthly subscription fee is informational only and never added to session spend."""
    cfg = CartesiaCreditBudgetConfig(
        plan_metadata_status="OPERATOR_SUPPLIED",
        monthly_subscription_usd=49.0,
        included_monthly_credits=1_250_000,
        overages_disabled=True,
    )
    assert cfg.credits_per_char_assumption_confirmed is False
    assert cfg.session_usd_spend_for_chars(4096) == 0.0
    assert cfg.estimated_overage_equivalent_usd(4096) is None

    tracker = CartesiaSessionCreditTracker(
        tenant_id="tenant-2j",
        session_id="sess-2j-1",
        config=cfg,
    )
    snap = tracker.snapshot()
    assert snap["plan_metadata_status"] == "OPERATOR_SUPPLIED"
    assert snap["monthly_subscription_usd"] == 49.0
    assert snap["included_monthly_credits"] == 1_250_000
    assert snap["account_balance_verified"] is False
    assert snap["usd_spend_charged_usd"] == 0.0


def test_cartesia_overages_enabled_without_explicit_rate_fails_closed():
    """When overages_disabled=False and overage_rate is None, fail closed with UNKNOWN_PROVIDER_PRICE."""
    cfg = CartesiaCreditBudgetConfig(overages_disabled=False, overage_rate_usd_per_m_credits=None)
    with pytest.raises(QualificationGuardrailError) as exc_info:
        cfg.session_usd_spend_for_chars(1000)
    assert exc_info.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE


def test_cartesia_live_mode_still_blocks_unknown_balance():
    """Unknown account balance continues to block live execution."""
    tracker = CartesiaSessionCreditTracker(
        tenant_id="tenant-2j",
        session_id="sess-2j-live-block",
        config=CartesiaCreditBudgetConfig(),
    )
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.reserve_turn(transport_mode=TransportMode.LIVE, initial_chars=10)
    assert exc_info.value.code == GuardrailErrorCode.UNKNOWN_CREDIT_BALANCE


def test_oss_security_md_has_no_internal_email_or_fictional_sla():
    txt = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "security@nexus-agent.internal" not in txt
    assert "within 48 hours" not in txt
    assert "Pending Owner Configuration" in txt or "pending owner configuration" in txt.lower()


def test_oss_readme_and_license_consistency():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Proposed%20(Pending%20Approval)" not in readme
    assert "Decision%20Pending" not in readme
    assert "License-Apache--2.0" in readme
    assert "Apache License 2.0" in readme

    adr = (REPO_ROOT / "docs" / "architecture" / "technology-decisions.md").read_text(encoding="utf-8")
    assert "Confirmed (Approved by Project Owner" in adr

    license_txt = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in license_txt
    assert "Version 2.0" in license_txt


def test_oss_dependencies_declare_httpx_and_psutil():
    root_pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    root_deps = "\n".join(root_pyproject["project"]["dependencies"])
    assert "httpx" in root_deps
    assert "psutil" in root_deps

    poc_pyproject = tomllib.loads((REPO_ROOT / "poc" / "voice-agent" / "pyproject.toml").read_text(encoding="utf-8"))
    poc_deps = "\n".join(poc_pyproject["project"]["dependencies"])
    assert "httpx" in poc_deps
    assert "psutil" in poc_deps

    reqs = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "httpx" in reqs
    assert "psutil" in reqs


def test_oss_gitignore_excludes_local_databases():
    gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("*.db", "*.sqlite", "*.sqlite3"):
        assert pattern in gi

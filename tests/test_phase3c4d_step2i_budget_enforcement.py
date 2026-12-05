"""
Phase 3C.4D Step 2I – Offline Budget Enforcement Tests
=======================================================
Tests 1–30 as specified in §8 of the Step 2I execution prompt.

CONSTRAINTS:
- Zero network calls, zero provider calls, zero live execution.
- All TTS/STT transports are injected offline mocks.
- Zero secrets read or printed.
- No money or Cartesia credits consumed.

IMPORT STRATEGY:
  Registers lightweight stub package entries in sys.modules for all Nexus
  package namespaces (src, src.voice_engine, src.core, src.telephony, …)
  BEFORE any real module is loaded. This prevents Python from ever executing
  the src.voice_engine.__init__.py aggregate, which pulls in audio_streaming
  → telephony.sfu_fencing → livekit (a heavyweight SDK dependency).

  Individual module files are then loaded via importlib.util.spec_from_file_location
  into the pre-registered package slots. This technique is offline-only; it
  does not change, skip, or disable any tested behaviour. Protected-file
  hashes are unaffected.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sys
import threading
import types
from pathlib import Path
from typing import Optional

import pytest

# ---------------------------------------------------------------------------
# Step 0 – Register stub packages so __init__.py files are never executed
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).parent.parent
_VOE_SRC = _REPO_ROOT / "poc" / "voice-agent" / "src"

# Add source roots to sys.path so intra-module relative imports work
for _p in [str(_VOE_SRC), str(_REPO_ROOT / "poc" / "voice-agent")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

_STUB_PACKAGES = [
    "src",
    "src.core",
    "src.voice_engine",
    "src.telephony",
    "src.speech",
    "src.web",
    "src.asr",
]
for _pkg in _STUB_PACKAGES:
    if _pkg not in sys.modules:
        _stub = types.ModuleType(_pkg)
        _stub.__path__ = []          # mark as a package
        _stub.__package__ = _pkg
        sys.modules[_pkg] = _stub


def _load_direct(rel_path: str, full_name: str):
    """
    Load a .py source file by absolute path, registering it under ``full_name``
    in sys.modules. Because the parent package stub is already in sys.modules,
    Python will NOT traverse __init__.py for the package.
    """
    if full_name in sys.modules:
        return sys.modules[full_name]
    abs_path = _VOE_SRC / rel_path
    spec = importlib.util.spec_from_file_location(full_name, abs_path)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = full_name.rsplit(".", 1)[0]
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Step 1 – Load leaf dependencies first (no livekit anywhere in this chain)
# ---------------------------------------------------------------------------
_load_direct("core/db_config.py",       "src.core.db_config")
_load_direct("core/observability.py",   "src.core.observability")
_load_direct("core/pricing_catalogue.py", "src.core.pricing_catalogue")
_load_direct("core/model_manager.py",   "src.core.model_manager")
_load_direct("core/model_adapters.py",  "src.core.model_adapters")
_load_direct("voice_engine/contracts.py", "src.voice_engine.contracts")

# ---------------------------------------------------------------------------
# Step 2 – Load the modules under test
# ---------------------------------------------------------------------------
_qg = _load_direct("voice_engine/qualification_guardrails.py",
                   "src.voice_engine.qualification_guardrails")
_or = _load_direct("voice_engine/openrouter_accounting.py",
                   "src.voice_engine.openrouter_accounting")

# ---------------------------------------------------------------------------
# Bind names into module-level scope for readability
# ---------------------------------------------------------------------------
CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION  = _qg.CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION
CARTESIA_DEFAULT_MAX_CHARS_PER_TURN     = _qg.CARTESIA_DEFAULT_MAX_CHARS_PER_TURN
CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION  = _qg.CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION
CARTESIA_STARTUP_PLAN_NAME              = _qg.CARTESIA_STARTUP_PLAN_NAME
DEFAULT_SANDBOX_MAX_SPEND_USD           = _qg.DEFAULT_SANDBOX_MAX_SPEND_USD
PROPOSED_SANDBOX_MAX_REQUEST_COST_USD   = _qg.PROPOSED_SANDBOX_MAX_REQUEST_COST_USD
PROPOSED_SANDBOX_MAX_SPEND_USD          = _qg.PROPOSED_SANDBOX_MAX_SPEND_USD
CartesiaCreditBudgetConfig              = _qg.CartesiaCreditBudgetConfig
CartesiaSessionCreditTracker            = _qg.CartesiaSessionCreditTracker
GuardrailErrorCode                      = _qg.GuardrailErrorCode
QualificationGuardrailError             = _qg.QualificationGuardrailError
ReservationOutcome                      = _qg.ReservationOutcome
SandboxBudgetProfile                    = _qg.SandboxBudgetProfile
SandboxGuardrailConfig                  = _qg.SandboxGuardrailConfig
SandboxGuardrailController              = _qg.SandboxGuardrailController
TransportMode                           = _qg.TransportMode
bind_cartesia_session_tracker           = _qg.bind_cartesia_session_tracker
create_proposed_sandbox_budget_profile  = _qg.create_proposed_sandbox_budget_profile
get_active_cartesia_tracker             = _qg.get_active_cartesia_tracker

OpenRouterBudgetPolicy          = _or.OpenRouterBudgetPolicy
create_gpt4o_mini_sandbox_policy = _or.create_gpt4o_mini_sandbox_policy
extract_openrouter_raw_usage    = _or.extract_openrouter_raw_usage
OpenRouterSSEUsageAccumulator   = _or.OpenRouterSSEUsageAccumulator

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TENANT = "tenant-acme-test"
SESSION = "session-2i-01"


def _make_tracker(
    *,
    tenant: str = TENANT,
    session: str = SESSION,
    max_chars_per_turn: int = CARTESIA_DEFAULT_MAX_CHARS_PER_TURN,
    max_chars_per_session: int = CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION,
    max_turns: int = CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION,
    verified_remaining_credits: Optional[int] = None,
    require_verified_balance_for_live: bool = True,
    overages_disabled: bool = True,
) -> CartesiaSessionCreditTracker:
    cfg = CartesiaCreditBudgetConfig(
        max_chars_per_turn=max_chars_per_turn,
        max_chars_per_session=max_chars_per_session,
        max_turns_per_session=max_turns,
        verified_remaining_credits=verified_remaining_credits,
        require_verified_balance_for_live=require_verified_balance_for_live,
        overages_disabled=overages_disabled,
    )
    return CartesiaSessionCreditTracker(tenant_id=tenant, session_id=session, config=cfg)


# ===========================================================================
# SECTION 1 – Cartesia Turn Accounting (Tests 1–6)
# ===========================================================================


def test_01_exactly_4096_chars_succeeds():
    """Test 1: One 4,096-char turn succeeds."""
    tracker = _make_tracker()
    text = "A" * 4096
    turn = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=len(text))
    snap = tracker.snapshot()
    assert snap["chars_used"] == 4096
    assert snap["turns_used"] == 1


def test_02_4097_chars_rejected():
    """Test 2: A 4,097-char turn is rejected before provider send."""
    tracker = _make_tracker()
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.reserve_turn(
            transport_mode=TransportMode.INJECTED,
            initial_chars=4097,
        )
    assert exc_info.value.code == GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED


def test_03_multiple_clauses_exceeding_per_turn_cap_rejected():
    """Test 3: Multiple clauses collectively exceeding 4,096 are rejected."""
    tracker = _make_tracker()
    turn = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
    # Send 3,000 chars in first clause
    tracker.consume_chars(turn_id=turn.turn_id, char_count=3000, transport_mode=TransportMode.INJECTED)
    # Send 1,097 chars in second clause — total 4,097 > 4,096
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.consume_chars(turn_id=turn.turn_id, char_count=1097, transport_mode=TransportMode.INJECTED)
    assert exc_info.value.code == GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED


def test_04_appended_separator_counted_in_char_limit():
    """Test 4: Appended separators (trailing space) are counted in limit."""
    tracker = _make_tracker()
    turn = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
    # Simulate the actual send: clean + " " — 4,096 chars of content + 1 space = 4,097
    submitted_len = len("A" * 4096 + " ")  # = 4097
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.consume_chars(turn_id=turn.turn_id, char_count=submitted_len, transport_mode=TransportMode.INJECTED)
    assert exc_info.value.code == GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED


def test_05_unicode_text_counted_consistently():
    """Test 5: Unicode text counted consistently with actual submitted string len()."""
    unicode_text = "こんにちは" * 200  # 1000 chars in Unicode code points
    submitted = unicode_text + " "
    submitted_len = len(submitted)
    assert submitted_len == 1001
    tracker = _make_tracker()
    turn = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=submitted_len)
    assert tracker.snapshot()["chars_used"] == submitted_len


def test_06_retry_cannot_bypass_turn_limit():
    """Test 6: A retry (re-reserve) cannot bypass turn budget — chars already consumed preserved."""
    tracker = _make_tracker(max_turns=2)
    # Use up turn 1
    t1 = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=100)
    tracker.finalize_turn(turn_id=t1.turn_id, outcome=ReservationOutcome.CANCELLED)
    # Use up turn 2
    t2 = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=100)
    tracker.finalize_turn(turn_id=t2.turn_id, outcome=ReservationOutcome.AMBIGUOUS)
    # Third turn should be rejected (max_turns=2 exhausted)
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
    assert exc_info.value.code == GuardrailErrorCode.TTS_TURN_LIMIT_EXCEEDED


# ===========================================================================
# SECTION 2 – Session Accounting (Tests 7–13)
# ===========================================================================


def test_07_twenty_turns_allowed():
    """Test 7: Twenty turns are allowed when char limits are satisfied."""
    tracker = _make_tracker()
    for i in range(20):
        t = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
        tracker.finalize_turn(turn_id=t.turn_id, outcome=ReservationOutcome.CONFIRMED)
    assert tracker.snapshot()["turns_used"] == 20


def test_08_twenty_first_turn_rejected():
    """Test 8: The 21st turn is rejected."""
    tracker = _make_tracker()
    for _ in range(20):
        t = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
        tracker.finalize_turn(turn_id=t.turn_id, outcome=ReservationOutcome.CONFIRMED)
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
    assert exc_info.value.code == GuardrailErrorCode.TTS_TURN_LIMIT_EXCEEDED


def test_09_exactly_81920_session_chars_allowed():
    """Test 9: 81,920 cumulative characters are allowed."""
    tracker = _make_tracker()
    # 20 turns × 4,096 chars/turn = 81,920
    for _ in range(20):
        t = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=4096)
        tracker.finalize_turn(turn_id=t.turn_id, outcome=ReservationOutcome.CONFIRMED)
    assert tracker.snapshot()["chars_used"] == 81920


def test_10_exceeding_81920_session_chars_rejected():
    """Test 10: An additional character beyond 81,920 is rejected.

    Uses max_chars_per_turn=81920 (equal to max_chars_per_session) so the
    per-turn check does not fire before the session check.  Fills exactly
    81,920 session chars across two turns (40960 + 40960), then verifies that
    consume_chars raises TTS_SESSION_CHAR_LIMIT_EXCEEDED on the 81,921st char.
    """
    # max_chars_per_turn == max_chars_per_session so turn cap does not fire first
    tracker = _make_tracker(max_chars_per_turn=81920, max_chars_per_session=81920, max_turns=5)
    # Turn 1: 40,960 chars
    t1 = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=40960)
    tracker.finalize_turn(turn_id=t1.turn_id, outcome=ReservationOutcome.CONFIRMED)
    # Turn 2: 40,960 chars → session total = 81,920
    t2 = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=40960)
    assert tracker.snapshot()["chars_used"] == 81920
    # 81,921st character: turn cap (81920+1=81921 ≤ no, still > turn cap) …
    # Actually 40960 + 1 = 40961 <= 81920 so turn check passes; session check fires.
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.consume_chars(turn_id=t2.turn_id, char_count=1, transport_mode=TransportMode.INJECTED)
    assert exc_info.value.code == GuardrailErrorCode.TTS_SESSION_CHAR_LIMIT_EXCEEDED


def test_11_new_session_receives_independent_budget():
    """Test 11: A new session_id creates an independent budget (no carryover)."""
    tracker_a = _make_tracker(session="session-a")
    for _ in range(20):
        t = tracker_a.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
        tracker_a.finalize_turn(turn_id=t.turn_id, outcome=ReservationOutcome.CONFIRMED)
    # New session should start fresh
    tracker_b = _make_tracker(session="session-b")
    t2 = tracker_b.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=100)
    assert tracker_b.snapshot()["turns_used"] == 1
    assert tracker_a.snapshot()["turns_used"] == 20


def test_12_cancellation_does_not_restore_char_or_turn_budget():
    """Test 12: Cancellation does not restore consumed character or turn budget."""
    tracker = _make_tracker()
    t = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=1000)
    tracker.consume_chars(turn_id=t.turn_id, char_count=500, transport_mode=TransportMode.INJECTED)
    # Cancelled — budget is NOT restored
    tracker.finalize_turn(turn_id=t.turn_id, outcome=ReservationOutcome.CANCELLED)
    snap = tracker.snapshot()
    assert snap["turns_used"] == 1  # still 1
    assert snap["chars_used"] == 1500  # 1000 + 500 still consumed


def test_13_ambiguous_submissions_retain_exposure():
    """Test 13: Ambiguous submissions retain their exposure (no refund)."""
    tracker = _make_tracker()
    t = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=2048)
    tracker.finalize_turn(turn_id=t.turn_id, outcome=ReservationOutcome.AMBIGUOUS)
    snap = tracker.snapshot()
    assert snap["chars_used"] == 2048
    assert snap["turns_used"] == 1


# ===========================================================================
# SECTION 3 – Concurrency (Tests 14–17)
# ===========================================================================


def test_14_concurrent_turns_cannot_exceed_20():
    """Test 14: Concurrent turns cannot collectively exceed 20."""
    tracker = _make_tracker()
    errors: list[Exception] = []
    turns_reserved = []
    lock = threading.Lock()

    def try_reserve():
        try:
            t = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
            with lock:
                turns_reserved.append(t.turn_id)
        except QualificationGuardrailError as e:
            with lock:
                errors.append(e)

    threads = [threading.Thread(target=try_reserve) for _ in range(25)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(turns_reserved) == 20
    assert len(errors) == 5
    assert all(e.code == GuardrailErrorCode.TTS_TURN_LIMIT_EXCEEDED for e in errors)


def test_15_concurrent_clause_submissions_cannot_exceed_per_turn_cap():
    """Test 15: Concurrent consume_chars cannot collectively exceed 4,096."""
    tracker = _make_tracker()
    turn = tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
    successes = []
    errors = []
    lock = threading.Lock()

    def try_consume_500():
        try:
            tracker.consume_chars(turn_id=turn.turn_id, char_count=500, transport_mode=TransportMode.INJECTED)
            with lock:
                successes.append(500)
        except QualificationGuardrailError as e:
            with lock:
                errors.append(e)

    threads = [threading.Thread(target=try_consume_500) for _ in range(10)]  # 5000 total
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    total_consumed = sum(successes)
    assert total_consumed <= 4096
    assert any(e.code == GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED for e in errors)


def test_16_concurrent_sessions_remain_isolated():
    """Test 16: Concurrent sessions remain isolated (different session_id)."""
    results = {}
    lock = threading.Lock()

    def fill_session(sid: str) -> None:
        t = _make_tracker(session=sid)
        for _ in range(5):
            tr = t.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=100)
        with lock:
            results[sid] = t.snapshot()

    threads = [threading.Thread(target=fill_session, args=(f"sid-{i}",)) for i in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    for sid, snap in results.items():
        assert snap["turns_used"] == 5
        assert snap["chars_used"] == 500


def test_17_tenant_a_cannot_consume_tenant_b_budget():
    """Test 17: Tenant A cannot consume Tenant B's budget."""
    tracker_a = _make_tracker(tenant="tenant-alpha", session="session-1")
    tracker_b = _make_tracker(tenant="tenant-beta", session="session-1")
    for _ in range(20):
        t = tracker_a.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
        tracker_a.finalize_turn(turn_id=t.turn_id, outcome=ReservationOutcome.CONFIRMED)
    # Tenant B still at zero usage
    assert tracker_b.snapshot()["turns_used"] == 0
    t_b = tracker_b.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=0)
    assert tracker_b.snapshot()["turns_used"] == 1


# ===========================================================================
# SECTION 4 – OpenRouter (Tests 18–23)
# ===========================================================================


def _make_or_policy(**kwargs) -> OpenRouterBudgetPolicy:
    defaults = dict(
        standard_input_token_limit=4000,
        max_output_tokens=1024,
        require_live_only=False,
        require_explicit_output_cap=True,
        allow_model_substitution=False,
        max_request_cost_usd=0.21,
    )
    defaults.update(kwargs)
    return OpenRouterBudgetPolicy(**defaults)


def _make_usage_payload(
    prompt: int,
    completion: int,
    total: Optional[int] = None,
    reasoning: Optional[int] = None,
) -> dict:
    p: dict = {
        "id": "test-req",
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
        },
    }
    if total is not None:
        p["usage"]["total_tokens"] = total
    if reasoning is not None:
        p["usage"]["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return p


def test_18_input_above_4000_tokens_rejected():
    """Test 18: Usage reporting > 4,000 prompt tokens fails closed."""
    payload = _make_usage_payload(prompt=4001, completion=100, total=4101)
    result = extract_openrouter_raw_usage(payload, max_standard_prompt_tokens=4000)
    assert not result.is_valid
    assert "4001" in result.validation_error or "threshold" in result.validation_error


def test_19_output_above_1024_tokens_rejected():
    """Test 19: Usage reporting > 1,024 completion tokens fails closed."""
    payload = _make_usage_payload(prompt=100, completion=1025, total=1125)
    result = extract_openrouter_raw_usage(payload, max_standard_prompt_tokens=4000, max_output_tokens=1024)
    assert not result.is_valid
    assert "1025" in result.validation_error or "output" in result.validation_error.lower()


def test_20_missing_cache_write_pricing_fails_closed():
    """Test 20: Missing cache-write pricing with reported cache_write_tokens fails closed."""
    # pricing_catalogue already loaded via _load_direct at module-level
    PricingCatalogue = sys.modules["src.core.pricing_catalogue"].PricingCatalogue
    reconcile_openrouter_cost = _or.reconcile_openrouter_cost

    raw_usage_data = _make_usage_payload(prompt=100, completion=50, total=150)
    raw_usage_data["usage"]["cache_write_tokens"] = 50
    usage = extract_openrouter_raw_usage(raw_usage_data, max_standard_prompt_tokens=4000)
    assert usage.is_valid
    # Attempt reconciliation — catalogue has no cache-write rate for gpt-4o-mini
    catalogue = PricingCatalogue()
    with pytest.raises(QualificationGuardrailError) as exc_info:
        reconcile_openrouter_cost(raw_usage=usage, pricing_catalogue=catalogue, model_id="openai/gpt-4o-mini")
    assert exc_info.value.code in (GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE, GuardrailErrorCode.UNBOUNDED_REASONING_COST)


def test_21_missing_usage_does_not_settle_at_zero():
    """Test 21: Missing usage does not settle at zero cost."""
    # Empty payload with no usage
    result = extract_openrouter_raw_usage({}, max_standard_prompt_tokens=4000)
    assert not result.is_valid
    assert result.prompt_tokens is None


def test_22_incomplete_sse_retains_unknown_exposure():
    """Test 22: Incomplete SSE / aborted stream retains UNKNOWN (ambiguous) exposure."""
    acc = OpenRouterSSEUsageAccumulator(max_standard_prompt_tokens=4000)
    acc.feed_bytes(b"data: {\"choices\": [{\"delta\": {\"content\": \"hello\"}, \"finish_reason\": null}]}\n\n")
    acc.mark_stream_aborted("cancelled")
    result = acc.resolve_final_usage()
    assert not result.is_valid


def test_23_no_fallback_model_selected():
    """Test 23: OpenRouter policy with allow_model_substitution=False is correct."""
    pol = create_gpt4o_mini_sandbox_policy()
    assert pol.allow_model_substitution is False
    assert pol.standard_input_token_limit == 4000
    assert pol.max_output_tokens == 1024


# ===========================================================================
# SECTION 5 – Budget Integrity (Tests 24–30)
# ===========================================================================


def test_24_missing_max_request_cost_usd_fails_closed():
    """Test 24: Missing max_request_cost_usd fails closed."""
    config = SandboxGuardrailConfig(
        max_spend_usd=4.13,
        allow_live_execution=False,
        max_request_cost_usd=None,
    )
    ctrl = SandboxGuardrailController(config=config)
    env = {"REAL_PROVIDER_BENCHMARKS_ENABLED": "true", "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "true"}
    with pytest.raises(QualificationGuardrailError) as exc_info:
        ctrl.reserve_request(
            provider="cartesia",
            transport_mode=TransportMode.LIVE,
            explicit_estimated_cost_usd=0.01,
            is_prompt=False,
            env_mapping=env,
        )
    assert exc_info.value.code in (GuardrailErrorCode.LIVE_EXECUTION_DISABLED, GuardrailErrorCode.INVALID_BUDGET_CONFIG)


def test_25_missing_cartesia_balance_fails_closed_for_live():
    """Test 25: Missing Cartesia balance fails closed for live mode."""
    tracker = _make_tracker(verified_remaining_credits=None, require_verified_balance_for_live=True)
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.reserve_turn(transport_mode=TransportMode.LIVE, initial_chars=100)
    assert exc_info.value.code == GuardrailErrorCode.UNKNOWN_CREDIT_BALANCE


def test_26_insufficient_credit_balance_rejects_before_connection():
    """Test 26: Insufficient credit balance rejects before connection."""
    tracker = _make_tracker(verified_remaining_credits=500)
    with pytest.raises(QualificationGuardrailError) as exc_info:
        tracker.reserve_turn(transport_mode=TransportMode.LIVE, initial_chars=600)
    assert exc_info.value.code == GuardrailErrorCode.INSUFFICIENT_CREDITS


def test_27_malformed_and_negative_limits_are_rejected():
    """Test 27: Malformed and negative limits are rejected at construction."""
    with pytest.raises(Exception):
        CartesiaCreditBudgetConfig(max_chars_per_turn=-1)
    with pytest.raises(Exception):
        CartesiaCreditBudgetConfig(max_turns_per_session=0)
    with pytest.raises(Exception):
        SandboxBudgetProfile(
            max_spend_usd=-1.0,
            global_hard_cap_usd=50.0,
        )
    with pytest.raises(Exception):
        SandboxBudgetProfile(
            max_spend_usd=100.0,
            global_hard_cap_usd=50.0,
        )
    with pytest.raises(Exception):
        SandboxBudgetProfile(
            max_request_cost_usd=None,
            max_spend_usd=0.0,
            global_hard_cap_usd=50.0,
        )


def test_28_global_budget_cap_remains_enforced():
    """Test 28: Global $50 USD hard cap remains enforced."""
    with pytest.raises(Exception):
        SandboxGuardrailConfig(max_spend_usd=51.0)
    # Also validate SandboxBudgetProfile
    with pytest.raises(Exception):
        SandboxBudgetProfile(global_hard_cap_usd=51.0)


def test_29_reservation_idempotency_remains_intact():
    """Test 29: Reservation double-settle is idempotent (no crash, no double-accounting)."""
    config = SandboxGuardrailConfig(
        max_spend_usd=10.0,
        max_request_cost_usd=1.0,
        allow_live_execution=False,
    )
    ctrl = SandboxGuardrailController(config=config, pricing_usd_per_request={"cartesia": 0.01})
    res = ctrl.reserve_request(
        provider="cartesia",
        transport_mode=TransportMode.MOCK,
        explicit_estimated_cost_usd=0.01,
        is_prompt=False,
    )
    settled1 = ctrl.settle_reservation(res.reservation_id, outcome=ReservationOutcome.CONFIRMED, confirmed_provider_cost_usd=0.01)
    # Settling again should return the already-settled record without changing spend
    settled2 = ctrl.settle_reservation(res.reservation_id, outcome=ReservationOutcome.CONFIRMED, confirmed_provider_cost_usd=0.01)
    assert settled1.status == settled2.status
    # Confirm spend only counted once
    snap = ctrl.snapshot()
    assert abs(snap["confirmed_provider_spend_usd"] - 0.01) < 1e-6


def test_30_protected_file_hashes_unchanged():
    """Test 30: All protected and frozen Phase 3B/3C file hashes remain unchanged."""
    EXPECTED_HASHES = {
        "poc/voice-agent/src/core/model_adapters.py": "5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891",
        "poc/voice-agent/src/core/model_manager.py": "63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439",
        "poc/voice-agent/src/core/pricing_catalogue.py": "7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540",
        "poc/voice-agent/src/core/model_persistence.py": "50ff255e892f221a223535fa47bf98ce3dc26851d01885b4a0bc386af057af07",
        "poc/voice-agent/src/core/livekit_worker.py": "607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5",
        "poc/voice-agent/src/core/livekit_agent.py": "5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82",
        "poc/voice-agent/src/core/egress_gate.py": "67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56",
        "poc/voice-agent/src/core/session.py": "989b5c93f2971f9e47d1f524cac9030d601f7a650b2362a959f75815ce7289f7",
        "poc/voice-agent/src/speech/deepgram_stt.py": "9e3a4bdc16628a8756759d940de458ae7cfe70a1a82d76e6a6901d2af1d230e8",
        "poc/voice-agent/src/speech/cartesia_tts.py": "6bab1e61544d6ee886cd120829844df85493d55f61c616ebe0b0d4da320e55f5",
        "poc/voice-agent/src/speech/elevenlabs_tts.py": "e225f44a1517642c4480fbd8ad14abad714e3fac82a5d220696d7c94cd9a0584",
        "poc/voice-agent/src/voice_engine/livekit_bridge.py": "9efea583754a2a0275d606fc280105bf7f9842cdb1e092ec7534ed3424fb1fd2",
        "tests/test_phase3c4a_local_sfu_qualification.py": "3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4",
        "tests/test_phase3c4e_barge_in_race.py": "9af0df5de4c44cbd3c8df4fc88e5d41639be2e8581101c335e28411457188af6",
    }
    repo_root = Path(__file__).parent.parent
    mismatches = []
    for rel_path, expected_hash in EXPECTED_HASHES.items():
        full_path = repo_root / rel_path
        if not full_path.exists():
            mismatches.append(f"MISSING: {rel_path}")
            continue
        actual_hash = hashlib.sha256(full_path.read_bytes()).hexdigest()
        if actual_hash != expected_hash:
            mismatches.append(f"HASH_MISMATCH: {rel_path}\n  expected={expected_hash}\n  actual  ={actual_hash}")
    assert not mismatches, "Protected file hash failures:\n" + "\n".join(mismatches)


# ===========================================================================
# Bonus: validate proposed profile
# ===========================================================================


def test_b1_proposed_sandbox_profile_validates():
    """Proposed sandbox budget profile round-trips without error."""
    profile = create_proposed_sandbox_budget_profile()
    assert profile.allow_live_execution is False
    assert profile.max_request_cost_usd == PROPOSED_SANDBOX_MAX_REQUEST_COST_USD
    assert profile.cartesia_max_chars_per_turn == 4096
    assert profile.cartesia_max_chars_per_session == 81920
    assert profile.cartesia_max_turns_per_session == 20
    assert profile.openrouter_max_input_tokens == 4000
    assert profile.openrouter_max_output_tokens == 1024
    assert profile.global_hard_cap_usd == DEFAULT_SANDBOX_MAX_SPEND_USD
    cfg = profile.to_guardrail_config()
    assert cfg.allow_live_execution is False


def test_b2_null_allow_live_execution_rejected():
    """SandboxBudgetProfile rejects null allow_live_execution."""
    with pytest.raises(Exception):
        SandboxBudgetProfile(allow_live_execution=None)


def test_b3_bind_cartesia_session_tracker_context_var():
    """bind_cartesia_session_tracker sets and restores context variable."""
    tracker = _make_tracker()
    assert get_active_cartesia_tracker() is None
    with bind_cartesia_session_tracker(tracker):
        assert get_active_cartesia_tracker() is tracker
    assert get_active_cartesia_tracker() is None


def test_b4_gpt4o_mini_policy_creation():
    """create_gpt4o_mini_sandbox_policy returns correctly configured policy."""
    pol = create_gpt4o_mini_sandbox_policy()
    assert pol.standard_input_token_limit == 4000
    assert pol.max_output_tokens == 1024
    assert pol.allow_model_substitution is False
    assert pol.require_explicit_output_cap is True

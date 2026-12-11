# Cartesia Startup Pricing Reconciliation (§11)
## Phase 3C.4D Step 2J

**File modified:** `poc/voice-agent/src/voice_engine/qualification_guardrails.py`  
**Status:** `VERIFIED` (code & tests) / `UNKNOWN` (live account balance & exact plan billing terms)

---

## 1. Discrepancy Investigated

- **Step 2I evidence docs** (`cartesia_credit_accounting.md`, `implementation_report.md`) documented `$45.0` monthly subscription and `1_000_000` included credits.
- **`qualification_guardrails.py`** (from Step 2I code) actually contained `CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD = 49.0` and `CARTESIA_STARTUP_INCLUDED_CREDITS = 1_250_000` (matching earlier planning), alongside `CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS = 45.0`.

---

## 2. Remediation Implemented

1. **Removed guessed immutable defaults:** `CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD`, `CARTESIA_STARTUP_INCLUDED_CREDITS`, and `CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS` now default to `None` (`CARTESIA_PLAN_METADATA_STATUS = "UNKNOWN"`).
2. **Separated concerns in `CartesiaCreditBudgetConfig`:**
   - Plan metadata: `plan_name`, `plan_metadata_status`, `monthly_subscription_usd`, `included_monthly_credits`, `overage_rate_usd_per_m_credits`.
   - Provider-pricing assumption: `credits_per_char = 1` with explicit `credits_per_char_assumption_confirmed: bool = False` flag requiring confirmation against the applicable model and account terms.
   - Account telemetry: `verified_remaining_credits: Optional[int] = None` (`UNKNOWN` by default), `overages_disabled: bool = True` (`OPERATOR-REPORTED`).
3. **Subscription excluded from variable cost:** `session_usd_spend_for_chars()` never includes `monthly_subscription_usd` and returns `0.0` when `overages_disabled=True`.
4. **Fail-closed overage rate:** If `overages_disabled=False` and `overage_rate_usd_per_m_credits is None`, `session_usd_spend_for_chars()` raises `QualificationGuardrailError(GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE)`.
5. **Hard limits preserved:** `4,096` chars/turn, `81,920` chars/session, `20` turns/session, and `UNKNOWN_CREDIT_BALANCE` live-mode block remain intact.
6. **Protected Phase 3B speech adapters:** `poc/voice-agent/src/speech/cartesia_tts.py` untouched.

"""Security guardrails, PII redaction, HMAC signature verification, and compliance checks."""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import hmac
import logging
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import zoneinfo

logger = logging.getLogger("nexus.voice.security")


class DestinationPolicy:
    """Explicit configurable policy for outbound telecommunications destinations."""

    DEFAULT_ALLOWED_COUNTRIES: List[str] = ["US", "CA", "IN", "GB", "AU"]
    
    # Premium-rate numbers, satellite services, and known high-risk International Revenue Sharing Fraud (IRSF) routes
    DEFAULT_BLOCKED_PATTERNS: List[str] = [
        r"^\+?1?900",       # US/Canada Premium 1-900
        r"^\+?1?976",       # US/Canada Premium 976
        r"^\+?1?809\d{7}",  # Dominican Republic / Caribbean PRS toll fraud
        r"^\+?881",         # Global Mobile Satellite System
        r"^\+?882",         # International Networks Satellite
        r"^\+?53",          # Cuba PRS fraud target
        r"^\+?252",         # Somalia IRSF target
    ]

    def __init__(
        self,
        allowed_countries: Optional[List[str]] = None,
        blocked_patterns: Optional[List[str]] = None,
        allow_toll_free: bool = True,
    ):
        self.allowed_countries = allowed_countries or self.DEFAULT_ALLOWED_COUNTRIES
        self.blocked_patterns = blocked_patterns or self.DEFAULT_BLOCKED_PATTERNS
        self.allow_toll_free = allow_toll_free


class VoiceSecurityValidator:
    """Enforces mandatory security, consent, telephony and tool authorizations."""

    # Pre-compiled regex patterns for PII detection
    RE_CREDIT_CARD = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
    RE_US_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
    # Aadhaar candidate pattern: 12 digits starting with 2-9 (UIDAI rule), optionally formatted with space or hyphen
    RE_INDIAN_AADHAAR = re.compile(r"\b[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}\b")
    RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b")

    # Verhoeff algorithm tables for Aadhaar checksum validation
    VERHOEFF_D = [
        [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
        [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
        [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
        [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
        [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
        [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
        [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
        [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
        [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
        [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
    ]
    VERHOEFF_P = [
        [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
        [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
        [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
        [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
        [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
        [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
        [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
        [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
    ]
    VERHOEFF_INV = [0, 4, 3, 2, 1, 5, 6, 7, 8, 9]

    # In-memory replay prevention cache (used only as fallback when no durable repo configured)
    _seen_webhooks: Dict[str, float] = {}
    _durable_telephony_repo: Optional[Any] = None

    @classmethod
    def set_durable_telephony_repo(cls, repo: Any) -> None:
        """Configures shared durable persistence (PostgreSQL/SQLite) for multi-worker replay protection."""
        cls._durable_telephony_repo = repo

    @classmethod
    def get_durable_telephony_repo(cls) -> Optional[Any]:
        return cls._durable_telephony_repo

    # North American area code to IANA timezone mapping (abridged primary regions)
    NANP_EASTERN_AREAS: Set[str] = {
        "201", "202", "203", "212", "215", "216", "239", "240", "248", "252",
        "267", "301", "302", "305", "315", "321", "330", "347", "352", "401",
        "404", "407", "410", "412", "434", "440", "443", "470", "475", "478",
        "484", "508", "516", "518", "540", "561", "570", "585", "603", "607",
        "609", "610", "617", "646", "678", "703", "704", "716", "717", "718",
        "724", "727", "732", "740", "754", "757", "770", "772", "774", "781",
        "786", "802", "803", "804", "813", "814", "828", "843", "845", "848",
        "856", "857", "860", "862", "863", "864", "865", "904", "908", "910",
        "914", "917", "919", "929", "937", "941", "954", "973", "978", "980", "984"
    }
    NANP_CENTRAL_AREAS: Set[str] = {
        "205", "214", "217", "218", "219", "224", "225", "228", "251", "256",
        "260", "262", "270", "281", "308", "309", "312", "314", "316", "318",
        "319", "320", "325", "331", "334", "337", "346", "361", "402", "405",
        "409", "414", "417", "469", "479", "501", "502", "507", "512", "515",
        "531", "534", "539", "563", "573", "580", "601", "605", "608", "612",
        "615", "618", "620", "630", "636", "641", "651", "660", "662", "701",
        "708", "712", "713", "715", "731", "763", "765", "769", "773", "779",
        "812", "815", "816", "830", "832", "847", "870", "901", "903", "913",
        "918", "920", "931", "936", "940", "952", "956", "972", "979"
    }
    NANP_MOUNTAIN_AREAS: Set[str] = {
        "303", "307", "385", "406", "435", "480", "505", "520", "575", "602",
        "623", "719", "720", "801", "928", "970"
    }
    NANP_PACIFIC_AREAS: Set[str] = {
        "206", "209", "213", "253", "310", "323", "360", "408", "415", "424",
        "425", "442", "503", "509", "510", "530", "541", "559", "562", "564",
        "619", "626", "628", "650", "657", "661", "702", "707", "714", "725",
        "747", "760", "775", "805", "818", "820", "831", "858", "909", "916",
        "925", "949", "951", "971"
    }
    NANP_TOLL_FREE: Set[str] = {"800", "888", "877", "866", "855", "844", "833"}

    @classmethod
    def luhn_check(cls, card_number_str: str) -> bool:
        """Validates potential credit card string with the Luhn checksum algorithm."""
        digits = [int(c) for c in card_number_str if c.isdigit()]
        if len(digits) < 13 or len(digits) > 19:
            return False
        checksum = 0
        reverse_digits = digits[::-1]
        for i, digit in enumerate(reverse_digits):
            if i % 2 == 1:
                doubled = digit * 2
                checksum += doubled - 9 if doubled > 9 else doubled
            else:
                checksum += digit
        return checksum % 10 == 0

    @classmethod
    def verhoeff_check(cls, num_str: str) -> bool:
        """Validates numerical string using the Verhoeff dihedral D5 checksum algorithm."""
        digits = [int(c) for c in num_str if c.isdigit()]
        if not digits:
            return False
        c = 0
        for i, digit in enumerate(reversed(digits)):
            c = cls.VERHOEFF_D[c][cls.VERHOEFF_P[i % 8][digit]]
        return c == 0

    @classmethod
    def generate_verhoeff_check_digit(cls, num_str: str) -> str:
        """Generates the single Verhoeff check digit for a string of digits."""
        digits = [int(c) for c in num_str if c.isdigit()]
        c = 0
        for i, digit in enumerate(reversed(digits)):
            c = cls.VERHOEFF_D[c][cls.VERHOEFF_P[(i + 1) % 8][digit]]
        return str(cls.VERHOEFF_INV[c])

    @classmethod
    def redact_pii(cls, text: str) -> Tuple[str, List[str]]:
        """Redacts sensitive PII from speech transcripts using rigorous checksums.
        
        Guarantees:
        - Payment Cards: Must pass Luhn checksum (13-19 digits).
        - US SSN: Formatted as XXX-XX-XXXX.
        - Indian Aadhaar: Spaced, unspaced, or hyphenated 12-digit string starting with 2-9
                          that satisfies the Verhoeff checksum.
        - Emails: Standard RFC-compliant address patterns.
        """
        redacted_items = []
        result = text

        # 1. Redact credit card numbers (verifying Luhn)
        for match in cls.RE_CREDIT_CARD.finditer(text):
            candidate = match.group(0)
            if cls.luhn_check(candidate):
                result = result.replace(candidate, "[REDACTED_PAYMENT_CARD]")
                if "PAYMENT_CARD" not in redacted_items:
                    redacted_items.append("PAYMENT_CARD")

        # 2. Redact US SSN
        if cls.RE_US_SSN.search(result):
            result = cls.RE_US_SSN.sub("[REDACTED_SSN]", result)
            redacted_items.append("US_SSN")

        # 3. Redact Indian Aadhaar (Spaced, hyphenated, or unspaced, verified with Verhoeff)
        for match in cls.RE_INDIAN_AADHAAR.finditer(result):
            candidate = match.group(0)
            digits = "".join(c for c in candidate if c.isdigit())
            if len(digits) == 12 and cls.verhoeff_check(digits):
                result = result.replace(candidate, "[REDACTED_AADHAAR]")
                if "INDIAN_AADHAAR" not in redacted_items:
                    redacted_items.append("INDIAN_AADHAAR")

        # 4. Redact Emails
        if cls.RE_EMAIL.search(result):
            result = cls.RE_EMAIL.sub("[REDACTED_EMAIL]", result)
            redacted_items.append("EMAIL")

        return result, redacted_items

    @classmethod
    def validate_outbound_destination(
        cls, phone_number: str, blocked_patterns: List[str]
    ) -> Tuple[bool, Optional[str]]:
        """Checks if destination number matches blocked toll fraud patterns."""
        clean_num = phone_number.strip().replace(" ", "").replace("-", "")
        for pattern in blocked_patterns:
            if re.search(pattern, clean_num):
                return False, f"Destination {phone_number} matches blocked toll fraud pattern: {pattern}"
        return True, None

    @classmethod
    def resolve_recipient_timezone(cls, phone_number: str) -> Optional[zoneinfo.ZoneInfo]:
        """Resolves recipient IANA timezone from phone number E.164 country and area codes."""
        clean_num = phone_number.strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
        if not clean_num.startswith("+"):
            if len(clean_num) == 10 and clean_num[0] in "23456789":
                clean_num = "+1" + clean_num
            elif len(clean_num) == 11 and clean_num.startswith("1"):
                clean_num = "+" + clean_num
            elif len(clean_num) == 10 and clean_num[0] in "6789":
                clean_num = "+91" + clean_num
            else:
                return None

        # India (+91)
        if clean_num.startswith("+91"):
            return zoneinfo.ZoneInfo("Asia/Kolkata")

        # United Kingdom (+44)
        if clean_num.startswith("+44"):
            return zoneinfo.ZoneInfo("Europe/London")

        # Australia (+61)
        if clean_num.startswith("+61"):
            return zoneinfo.ZoneInfo("Australia/Sydney")

        # North America (+1)
        if clean_num.startswith("+1") and len(clean_num) >= 12:
            area_code = clean_num[2:5]
            if area_code in cls.NANP_EASTERN_AREAS:
                return zoneinfo.ZoneInfo("America/New_York")
            if area_code in cls.NANP_CENTRAL_AREAS:
                return zoneinfo.ZoneInfo("America/Chicago")
            if area_code in cls.NANP_MOUNTAIN_AREAS:
                return zoneinfo.ZoneInfo("America/Denver")
            if area_code in cls.NANP_PACIFIC_AREAS:
                return zoneinfo.ZoneInfo("America/Los_Angeles")
            if area_code == "907":
                return zoneinfo.ZoneInfo("America/Anchorage")
            if area_code == "808":
                return zoneinfo.ZoneInfo("Pacific/Honolulu")
            if area_code in cls.NANP_TOLL_FREE:
                # Toll free numbers have no single local timezone; fail closed for consumer telemarketing
                return None

        return None

    @classmethod
    def validate_calling_hours_for_destination(
        cls,
        phone_number: str,
        start_hour: int = 9,
        end_hour: int = 21,
        reference_dt: Optional[datetime] = None,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """Fails closed if timezone cannot be established. Validates recipient local calling hours."""
        tz = cls.resolve_recipient_timezone(phone_number)
        if tz is None:
            return (
                False,
                f"CANNOT_RESOLVE_RECIPIENT_TIMEZONE: Destination '{phone_number}' cannot be mapped to a "
                "verified recipient timezone. Outbound dialing blocked to ensure TCPA/TRAI compliance.",
                None,
            )

        now_in_tz = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
        local_hour = now_in_tz.hour

        if not (start_hour <= local_hour < end_hour):
            return (
                False,
                f"OUTSIDE_PERMISSIBLE_CALLING_HOURS: Local time in {tz.key} is {now_in_tz.strftime('%H:%M')}. "
                f"Permissible outbound hours are strictly between {start_hour:02d}:00 and {end_hour:02d}:00.",
                tz.key,
            )

        return True, None, tz.key

    @classmethod
    def validate_calling_hours(cls, local_hour: int, start_hour: int = 9, end_hour: int = 21) -> bool:
        """Legacy helper enforcing numerical bounds (09:00 - 21:00)."""
        return start_hour <= local_hour < end_hour

    @classmethod
    def validate_webhook_timestamp_and_replay(
        cls,
        identifier: str,
        timestamp: Optional[float],
        max_drift_seconds: float = 300.0,
        tenant_id: str = "default_tenant",
        carrier: str = "unknown",
        payload_hash: str = "",
    ) -> Tuple[bool, Optional[str]]:
        """Validates timestamp window and protects against replay attacks using durable storage."""
        now = time.time()

        # 1. Check timestamp drift if timestamp provided
        if timestamp is not None:
            drift = abs(now - timestamp)
            if drift > max_drift_seconds:
                return False, f"WEBHOOK_TIMESTAMP_EXPIRED: Timestamp drift ({drift:.1f}s) exceeds window ({max_drift_seconds}s)."

        # 2. Check and record in durable repository if configured
        if cls._durable_telephony_repo is not None:
            p_hash = payload_hash or hashlib.sha256(identifier.encode("utf-8")).hexdigest()
            success, err = cls._durable_telephony_repo.record_webhook_event(
                tenant_id=tenant_id,
                event_id=identifier,
                carrier=carrier,
                payload_hash=p_hash,
            )
            if not success:
                return False, f"REPLAY_ATTACK_DETECTED: Webhook identifier '{identifier}' was already processed by durable ledger."
            return True, None

        import os
        env = os.environ.get("ENVIRONMENT", "").strip().lower()
        nexus_env = os.environ.get("NEXUS_ENV", "").strip().lower()
        if env in ("staging", "production", "prod") or nexus_env in ("staging", "production", "prod"):
            return False, "REPLAY_STORE_UNCONFIGURED: Durable telephony repository is required in staging/production."

        # 3. Fallback (unit/local dev only): Clean up expired in-memory replay cache entries
        expired_keys = [k for k, exp in cls._seen_webhooks.items() if exp < now]
        for k in expired_keys:
            del cls._seen_webhooks[k]

        # 4. In-memory replay check
        if identifier in cls._seen_webhooks:
            return False, f"REPLAY_ATTACK_DETECTED: Webhook identifier '{identifier}' was already processed."

        # Record in replay cache with TTL (window * 2)
        cls._seen_webhooks[identifier] = now + (max_drift_seconds * 2)
        return True, None

    @classmethod
    def reconstruct_public_url(
        cls,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        client_ip: Optional[str] = None,
        trusted_proxies: Optional[List[str]] = None,
    ) -> str:
        """
        Reconstructs canonical public URL from reverse-proxy headers (X-Forwarded-Proto, X-Forwarded-Host)
        ONLY when client_ip is explicitly listed in trusted_proxies.
        If client_ip is untrusted, absent, or trusted_proxies is empty, forwarded headers
        are strictly ignored to prevent URL-spoofing attacks.
        """
        if not headers or not client_ip or not trusted_proxies:
            return url

        if client_ip not in trusted_proxies:
            logger.warning(
                f"Untrusted peer IP '{client_ip}' sent X-Forwarded headers. "
                "Ignoring forwarded headers for signature validation."
            )
            return url

        header_map = {k.lower(): v for k, v in headers.items()}
        proto = header_map.get("x-forwarded-proto")
        host = header_map.get("x-forwarded-host")
        if not proto or not host:
            return url

        from urllib.parse import urlparse
        parsed = urlparse(url)
        path = parsed.path
        if parsed.query:
            path += f"?{parsed.query}"
        return f"{proto}://{host}{path}"

    @classmethod
    def validate_twilio_signature(
        cls,
        url: str,
        post_data: Any,
        signature: str,
        auth_token: str,
        timestamp: Optional[float] = None,
        tenant_id: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        client_ip: Optional[str] = None,
        trusted_proxies: Optional[List[str]] = None,
    ) -> bool:
        """
        Validates standard Twilio webhook X-Twilio-Signature BEFORE mutating replay state.
        Rejects forged signatures cleanly without polluting durable webhook event storage.
        """
        if not signature or not auth_token or not url:
            return False
        effective_tenant = (tenant_id or "").strip()
        if not effective_tenant:
            logger.warning("Twilio signature verification rejected: missing server-resolved tenant_id.")
            return False

        canonical_url = cls.reconstruct_public_url(url, headers, client_ip, trusted_proxies)

        # 1. Verify HMAC-SHA1 signature FIRST (never mutate replay state on unauthenticated requests)
        from src.telephony.twilio_validator import TwilioRequestValidator
        validator = TwilioRequestValidator(auth_token=auth_token)
        if not validator.validate(canonical_url, post_data, signature):
            return False

        # 2. Durable replay defense AFTER signature verification
        payload_digest = hashlib.sha256(f"{canonical_url}:{post_data}".encode("utf-8")).hexdigest()
        valid_replay, _ = cls.validate_webhook_timestamp_and_replay(
            identifier=signature,
            timestamp=timestamp,
            tenant_id=effective_tenant,
            carrier="twilio",
            payload_hash=payload_digest,
        )
        return valid_replay

    @classmethod
    def validate_exotel_token(
        cls,
        headers: Dict[str, str],
        expected_token: str,
        timestamp: Optional[float] = None,
        request_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        payload_hash: Optional[str] = None,
    ) -> bool:
        """
        Validates incoming Exotel webhook authorization token BEFORE durable replay check.
        Uses event-aware identifier so distinct lifecycle callbacks for the same CallSid succeed
        while identical replays are blocked.
        """
        lowered = {str(k).lower(): v for k, v in headers.items()}
        auth_header = (
            lowered.get("authorization")
            or lowered.get("x-exotel-signature")
            or lowered.get("x-nexus-token")
        )
        if not auth_header or not expected_token:
            return False
        effective_tenant = (tenant_id or "").strip()
        if not effective_tenant:
            logger.warning("Exotel token verification rejected: missing server-resolved tenant_id.")
            return False

        token = auth_header.replace("Bearer ", "").strip()
        if not hmac.compare_digest(token, expected_token):
            return False

        # Enforce event-aware durable replay protection when request_id, payload_hash, or timestamp supplied
        if request_id or payload_hash or timestamp is not None:
            event_parts = f"{request_id or ''}:{payload_hash or ''}:{timestamp if timestamp is not None else ''}"
            cache_id = f"exo:{hashlib.sha256(event_parts.encode('utf-8')).hexdigest()[:48]}"
            valid_replay, _ = cls.validate_webhook_timestamp_and_replay(
                identifier=cache_id,
                timestamp=timestamp,
                tenant_id=effective_tenant,
                carrier="exotel",
                payload_hash=payload_hash or cache_id,
            )
            if not valid_replay:
                return False

        return True

    @classmethod
    def authorize_tool_execution(
        cls,
        tool_name: str,
        risk_level: str,
        requires_out_of_band_auth: bool,
        user_confirmed: bool = False,
        out_of_band_verified: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """Applies least-privilege guardrails to tool executions during voice calls."""
        # Level 1: Read-Only
        if risk_level == "read_only":
            return True, None

        # Level 2: Idempotent Modification
        if risk_level == "idempotent_modification":
            if not user_confirmed:
                return False, f"Tool '{tool_name}' requires explicit verbal user confirmation before execution."
            return True, None

        # Level 3: Destructive / Financial Action
        if risk_level == "destructive_financial" or requires_out_of_band_auth:
            if not out_of_band_verified:
                return (
                    False,
                    f"Tool '{tool_name}' cannot be executed via voice command alone. "
                    "Mandatory out-of-band verification (SMS OTP or human sign-off) required.",
                )
            return True, None

        return False, f"Unknown tool risk level: '{risk_level}'"

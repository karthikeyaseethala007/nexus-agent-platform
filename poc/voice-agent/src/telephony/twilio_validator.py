"""Official Twilio RequestValidator implementation supporting form data, repeated params, and JSON bodySHA256."""

from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Any, Dict, List, Optional, Union
from urllib.parse import parse_qs, urlparse


class TwilioRequestValidator:
    """Official Twilio webhook signature validator matching twilio-python RequestValidator behavior.
    
    Capabilities:
    1. Validates standard application/x-www-form-urlencoded webhooks.
    2. Supports repeated parameter names (lists of values sorted per key).
    3. Supports application/json webhooks using raw body and the official bodySHA256 URL query parameter.
    4. Uses constant-time hmac.compare_digest for all signature comparisons.
    5. Completely eliminates reliance on unsigned headers.
    """

    def __init__(self, auth_token: str):
        if not auth_token:
            raise ValueError("Twilio auth_token must be a non-empty string.")
        self.auth_token = auth_token

    def compute_signature(self, url: str, params: Optional[Dict[str, Any]] = None) -> str:
        """Computes expected X-Twilio-Signature for a given URL and POST parameters."""
        data_to_sign = url
        if params:
            for key in sorted(params.keys()):
                val = params[key]
                if isinstance(val, (list, tuple)):
                    for subval in sorted(val):
                        data_to_sign += f"{key}{subval}"
                else:
                    data_to_sign += f"{key}{val}"

        digest = hmac.new(
            self.auth_token.encode("utf-8"),
            data_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
        return base64.b64encode(digest).decode("utf-8")

    def validate(
        self,
        url: str,
        params: Union[Dict[str, Any], str, bytes, None],
        signature: str,
    ) -> bool:
        """Validates incoming webhook signature against URL and form or raw JSON body."""
        if not signature or not url:
            return False

        # If params is a string or bytes, handle as raw body (Twilio JSON validation with bodySHA256)
        if isinstance(params, (str, bytes)):
            return self.validate_json(url, params, signature)

        expected_sig = self.compute_signature(url, params)
        return hmac.compare_digest(expected_sig, signature)

    def validate_json(self, url: str, raw_body: Union[str, bytes], signature: str) -> bool:
        """Validates JSON webhook signature per Twilio specification with bodySHA256."""
        parsed = urlparse(url)
        query_params = parse_qs(parsed.query)

        body_sha_list = query_params.get("bodySHA256")
        if not body_sha_list:
            return False

        provided_sha = body_sha_list[0]
        raw_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
        computed_sha = hashlib.sha256(raw_bytes).hexdigest()

        if not hmac.compare_digest(provided_sha.lower(), computed_sha.lower()):
            return False

        # In Twilio's JSON validation, the signature is computed on the full URL (which contains bodySHA256)
        expected_sig = self.compute_signature(url, params=None)
        return hmac.compare_digest(expected_sig, signature)

    @classmethod
    def build_twilio_json_url(cls, base_url: str, raw_body: Union[str, bytes]) -> str:
        """Utility for test fixtures: appends official bodySHA256 query param to URL."""
        raw_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
        body_sha = hashlib.sha256(raw_bytes).hexdigest()
        delimiter = "&" if "?" in base_url else "?"
        return f"{base_url}{delimiter}bodySHA256={body_sha}"

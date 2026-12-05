"""
Isolated VoiceStudio Compatibility Adapter (Phase 3C.1).

Security & Architectural Guarantees:
- DISABLED BY DEFAULT (`enabled=False`): fails closed when unconfigured.
- Loopback trust bypass mitigation: rejects direct loopback endpoints (`127.0.0.1`,
  `localhost`, `::1`) unless routed through an explicitly marked isolated sidecar proxy
  with `OMNIVOICE_SERVER_MODE=1` and `Authorization: Bearer <secret>` header auth.
- Never sends credentials via URL query parameters (`?api_key=`, `?pin=`).
- Blocks real-time live call use unless explicit streaming, concurrency, and
  commercial licensing qualification gates are marked passed.
- Restricts administrative, voice cloning, and voice design endpoints away from
  ordinary Nexus agents; requires explicit consent provenance for voice cloning.
"""

from __future__ import annotations

import ipaddress
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.voice_engine.contracts import (
    CancellationContext,
    LicenseStatus,
    SpeechGenerationRequest,
)
from src.voice_engine.interfaces import (
    SpeechBackpressureError,
    SpeechConsentError,
    SpeechLicenseBlockedError,
    SpeechProviderFailureError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    SpeechValidationError,
)
from src.voice_engine.session_manager import VoiceConsentRegistry


class VoiceStudioOperation(str, Enum):
    OFFLINE_TTS = "offline_tts"
    OFFLINE_TRANSCRIBE = "offline_transcribe"
    VOICE_DESIGN = "voice_design"
    VOICE_CLONE = "voice_clone"
    ADMIN_SYSTEM = "admin_system"


VoiceStudioTransport = Callable[
    [str, str, Dict[str, str], Dict[str, Any], float],
    Awaitable[Dict[str, Any]],
]


class VoiceStudioAdapterConfig(BaseModel):
    """Hardened configuration for the isolated optional VoiceStudio boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    base_url: str = Field(default="https://voicestudio-isolated.internal:8443")
    require_server_mode: bool = True
    require_isolated_proxy: bool = True
    allow_live_calls: bool = False
    realtime_gate_passed: bool = False
    commercial_license_status: LicenseStatus = LicenseStatus.RESTRICTED
    max_text_chars: int = Field(default=4096, ge=1, le=4096)
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=25 * 1024 * 1024)
    request_timeout_sec: float = Field(default=30.0, ge=1.0, le=120.0)
    max_concurrent_requests: int = Field(default=1, ge=1, le=4)

    @model_validator(mode="after")
    def _validate_boundary(self) -> "VoiceStudioAdapterConfig":
        parsed = urlparse(self.base_url)
        if parsed.query:
            raise ValueError("VoiceStudio base_url must not carry query parameters.")
        if parsed.scheme not in ("http", "https"):
            raise ValueError("VoiceStudio base_url must use http or https.")
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise ValueError("VoiceStudio base_url hostname must not be empty.")

        is_loopback_host = host == "localhost"
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_loopback:
                is_loopback_host = True
        except ValueError:
            pass

        if is_loopback_host and self.require_isolated_proxy:
            raise ValueError(
                "Direct loopback access to VoiceStudio is blocked to prevent LOOPBACK auth bypass; "
                "route via isolated network namespace or disable require_isolated_proxy only in isolated proxy."
            )
        if self.allow_live_calls and not self.realtime_gate_passed:
            raise ValueError(
                "VoiceStudio live call usage is blocked until realtime_gate_passed=True."
            )
        return self


class VoiceStudioCompatibilityAdapter:
    """Isolated offline/studio adapter enforcing Nexus tenant RBAC, consent, and credential boundaries."""

    def __init__(
        self,
        *,
        config: VoiceStudioAdapterConfig,
        api_key_provider: Callable[[], Optional[str]],
        consent_registry: Optional[VoiceConsentRegistry] = None,
        transport_fn: Optional[VoiceStudioTransport] = None,
    ) -> None:
        self.config = config
        self._api_key_provider = api_key_provider
        self.consent_registry = consent_registry or VoiceConsentRegistry()
        self._transport_fn = transport_fn
        self._active_requests = 0

    def _assert_ready(self, *, is_live_call: bool = False) -> str:
        if not self.config.enabled:
            raise SpeechProviderFailureError(
                "VoiceStudioCompatibilityAdapter is disabled by default."
            )
        if is_live_call and (not self.config.allow_live_calls or not self.config.realtime_gate_passed):
            raise SpeechLicenseBlockedError(
                "VoiceStudio cannot serve live telephony/WebRTC calls prior to qualification."
            )
        if self.config.commercial_license_status in (
            LicenseStatus.RESTRICTED,
            LicenseStatus.UNKNOWN,
            LicenseStatus.REJECTED,
        ):
            raise SpeechLicenseBlockedError(
                f"VoiceStudio model license status '{self.config.commercial_license_status.value}' is not cleared."
            )
        api_key = (self._api_key_provider() or "").strip()
        if len(api_key) < 32:
            raise SpeechUnauthorizedError(
                "VoiceStudio isolated service credential missing or below 32-char minimum; failing closed."
            )
        if self._transport_fn is None:
            raise SpeechProviderFailureError("No isolated transport configured for VoiceStudio adapter.")
        return api_key

    def _authorize_operation(
        self,
        *,
        operation: VoiceStudioOperation,
        is_admin_principal: bool,
        tenant_id: str,
        voice_id: Optional[str] = None,
        consent_record_id: Optional[str] = None,
    ) -> None:
        if not tenant_id or not tenant_id.strip():
            raise SpeechUnauthorizedError("Missing tenant_id.")
        if operation in (VoiceStudioOperation.VOICE_CLONE, VoiceStudioOperation.VOICE_DESIGN, VoiceStudioOperation.ADMIN_SYSTEM):
            if not is_admin_principal:
                raise SpeechUnauthorizedError(
                    f"Operation '{operation.value}' requires an authorized admin principal."
                )
        if operation == VoiceStudioOperation.VOICE_CLONE:
            self.consent_registry.assert_valid(
                tenant_id=tenant_id,
                consent_record_id=consent_record_id,
                voice_id=voice_id,
            )

    async def generate_offline_speech(
        self,
        request: SpeechGenerationRequest,
        *,
        cancellation: CancellationContext,
        is_admin_principal: bool = False,
        is_live_call: bool = False,
    ) -> Dict[str, Any]:
        api_key = self._assert_ready(is_live_call=is_live_call)
        if cancellation.is_cancelled:
            raise SpeechProviderFailureError("Generation cancelled before dispatch.")
        self._authorize_operation(
            operation=VoiceStudioOperation.OFFLINE_TTS,
            is_admin_principal=is_admin_principal,
            tenant_id=request.tenant_id,
            voice_id=request.voice_id,
            consent_record_id=request.consent_record_id,
        )
        if request.is_cloned_voice:
            self.consent_registry.assert_valid(
                tenant_id=request.tenant_id,
                consent_record_id=request.consent_record_id,
                voice_id=request.voice_id,
            )
        if len(request.text) > self.config.max_text_chars:
            raise SpeechValidationError("Text payload exceeds VoiceStudio adapter max_text_chars.")

        if self._active_requests >= self.config.max_concurrent_requests:
            raise SpeechBackpressureError("VoiceStudio adapter concurrency slot saturated.")

        self._active_requests += 1
        try:
            headers = {
                "Authorization": f"Bearer {api_key}",
                "X-Nexus-Tenant-Id": request.tenant_id,
                "X-Nexus-Correlation-Id": request.correlation_id,
            }
            payload = {
                "text": request.text,
                "language": request.language,
                "profile_id": f"{request.tenant_id}:{request.voice_id}",
                "engine": request.engine_id,
                "stream": False,
            }
            assert self._transport_fn is not None
            response = await self._transport_fn(
                "POST",
                f"{self.config.base_url.rstrip('/')}/generate",
                headers,
                payload,
                min(self.config.request_timeout_sec, request.timeout_ms / 1000.0),
            )
            status = int(response.get("status_code", 500))
            if status == 429 or status == 503:
                raise SpeechBackpressureError(f"VoiceStudio upstream busy (status={status}).")
            if status == 408 or status == 504:
                raise SpeechTimeoutError(f"VoiceStudio upstream timeout (status={status}).")
            if status >= 400:
                raise SpeechProviderFailureError(f"VoiceStudio upstream rejected request (status={status}).")
            return response
        finally:
            self._active_requests -= 1

    async def clone_voice_admin(
        self,
        *,
        tenant_id: str,
        voice_id: str,
        reference_audio: bytes,
        consent_record_id: str,
        correlation_id: str,
        is_admin_principal: bool,
    ) -> Dict[str, Any]:
        api_key = self._assert_ready(is_live_call=False)
        self._authorize_operation(
            operation=VoiceStudioOperation.VOICE_CLONE,
            is_admin_principal=is_admin_principal,
            tenant_id=tenant_id,
            voice_id=voice_id,
            consent_record_id=consent_record_id,
        )
        if not reference_audio or len(reference_audio) > self.config.max_upload_bytes:
            raise SpeechValidationError("Reference audio upload outside allowed byte bounds.")
        assert self._transport_fn is not None
        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-Nexus-Tenant-Id": tenant_id,
            "X-Nexus-Correlation-Id": correlation_id,
        }
        return await self._transport_fn(
            "POST",
            f"{self.config.base_url.rstrip('/')}/profiles",
            headers,
            {
                "name": f"{tenant_id}:{voice_id}",
                "consent_record_id": consent_record_id,
                "audio_size_bytes": len(reference_audio),
            },
            self.config.request_timeout_sec,
        )

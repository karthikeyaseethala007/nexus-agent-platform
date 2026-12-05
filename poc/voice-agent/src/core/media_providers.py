"""
Replaceable AI Media Provider Adapters, Selection Router, Credential Isolation,
and SSRF-Safe Download Validation (Stage 3G.4).

Covers:
- Image generation (`ImageProviderAdapter`)
- Video generation (`VideoProviderAdapter` from media_adapters)
- Audio / voiceover generation (`AudioProviderAdapter` from media_adapters)
- Speech transcription (`WhisperTranscriptionAdapter` from media_adapters)
- Provider selection (capability, tenant auth, cost cap, rate limit)
- Strict SSRF URL validation and bounded download verification
"""

from __future__ import annotations

import ipaddress
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence, Set, Tuple
from urllib.parse import urlparse

from .media_adapters import (
    AudioProviderAdapter,
    UnsupportedMediaCapabilityError,
    VideoProviderAdapter,
    WhisperTranscriptionAdapter,
)


class MediaProviderError(RuntimeError):
    """Base error for media provider selection, configuration, or response failures."""


class MediaProviderSecurityError(MediaProviderError):
    """Raised on SSRF, disallowed download URL, or credential isolation violations."""


class MediaProviderRateLimitError(MediaProviderError):
    """Raised when a tenant exceeds configured per-provider request rate limits."""


class MediaProviderCostLimitError(MediaProviderError):
    """Raised when estimated or actual provider cost exceeds tenant/project budget."""


# ---------------------------------------------------------------------------
# 1. Image Generation Adapter Contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImageProviderCapabilities:
    provider_id: str
    supports_text_to_image: bool = True
    supported_aspect_ratios: Tuple[str, ...] = ("16:9", "9:16", "1:1")
    max_width: int = 1920
    max_height: int = 1080
    estimated_cost_per_image_usd: float = 0.02


@dataclass(frozen=True)
class ImageGenerationRequest:
    prompt: str
    aspect_ratio: str = "16:9"
    width: int = 1280
    height: int = 720
    model_id: Optional[str] = None


@dataclass(frozen=True)
class ImageGenerationResult:
    provider_job_id: str
    status: str  # COMPLETED | FAILED | UNKNOWN
    output_path: Optional[str] = None
    download_url: Optional[str] = None
    mime_type: str = "image/png"
    width: int = 0
    height: int = 0
    cost_usd: float = 0.0
    error: Optional[str] = None


class ImageProviderAdapter(Protocol):
    capabilities: ImageProviderCapabilities

    async def generate_image(self, req: ImageGenerationRequest) -> ImageGenerationResult:
        ...


def validate_image_request(caps: ImageProviderCapabilities, req: ImageGenerationRequest) -> None:
    if not caps.supports_text_to_image:
        raise UnsupportedMediaCapabilityError(f"Provider '{caps.provider_id}' does not support text_to_image.")
    if not (req.prompt or "").strip():
        raise MediaProviderError("Image generation prompt is required.")
    if req.aspect_ratio not in caps.supported_aspect_ratios:
        raise UnsupportedMediaCapabilityError(
            f"Aspect ratio '{req.aspect_ratio}' not supported by '{caps.provider_id}'."
        )
    if req.width <= 0 or req.height <= 0 or req.width > caps.max_width or req.height > caps.max_height:
        raise UnsupportedMediaCapabilityError(
            f"Image dimensions {req.width}x{req.height} exceed max {caps.max_width}x{caps.max_height}."
        )


# ---------------------------------------------------------------------------
# 2. SSRF & Download Validation
# ---------------------------------------------------------------------------


def validate_provider_download_url(
    url: str,
    *,
    allowed_hosts: Optional[Sequence[str]] = None,
) -> str:
    """
    Strictly validates an external provider artifact download URL against SSRF.
    Requires HTTPS, non-empty host, optional host allowlist, and public IP resolution.
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise MediaProviderSecurityError("Empty provider download URL.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise MediaProviderSecurityError(f"Provider download URL must use https:// (got '{parsed.scheme}').")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise MediaProviderSecurityError(f"Blocked loopback/local download host '{host}'.")

    if allowed_hosts:
        norm_allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
        if host not in norm_allowed:
            raise MediaProviderSecurityError(f"Download host '{host}' is not in configured provider allowlist.")

    try:
        ip_obj = ipaddress.ip_address(host)
        ips = [ip_obj]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            ips = [ipaddress.ip_address(info[4][0]) for info in infos]
        except socket.gaierror as exc:
            raise MediaProviderSecurityError(f"Failed to resolve provider download host '{host}': {exc}") from exc

    for ip in ips:
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise MediaProviderSecurityError(f"Blocked non-public IP '{ip}' for provider download host '{host}'.")

    return cleaned


def validate_downloaded_bytes(
    data: bytes,
    *,
    expected_kind: str,
    max_bytes: int = 100 * 1024 * 1024,
) -> bytes:
    """Validates downloaded provider bytes are non-empty, bounded, and non-HTML."""
    if not data:
        raise MediaProviderError("Provider returned empty artifact payload.")
    if len(data) > max_bytes:
        raise MediaProviderError(f"Provider artifact exceeds max_bytes ({max_bytes}).")
    head = data[:64].lstrip().lower()
    if expected_kind in ("image", "video", "audio") and (head.startswith(b"<!doctype html") or head.startswith(b"<html")):
        raise MediaProviderSecurityError("Provider returned HTML instead of binary media.")
    return data


# ---------------------------------------------------------------------------
# 3. Credential Isolation (Reuses Nexus ModelManager / ModelRepo)
# ---------------------------------------------------------------------------


def resolve_media_provider_credential(
    *,
    tenant_id: str,
    provider_id: str,
    model_manager: Optional[Any] = None,
    model_repo: Optional[Any] = None,
) -> Optional[str]:
    """
    Retrieves tenant-scoped provider credentials strictly via Nexus's
    ModelManager or ModelRepository. Never invents or logs secrets.
    """
    if model_manager is not None and hasattr(model_manager, "get_tenant_credential"):
        try:
            cred = model_manager.get_tenant_credential(tenant_id, provider_id)
            if cred:
                return str(cred)
        except Exception:
            pass
    if model_repo is not None and hasattr(model_repo, "get_tenant_credential"):
        try:
            rec = model_repo.get_tenant_credential(tenant_id, provider_id)
            if isinstance(rec, dict) and rec.get("api_key"):
                return str(rec["api_key"])
            if isinstance(rec, str) and rec:
                return rec
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# 4. Provider Registration & Selection Router
# ---------------------------------------------------------------------------


@dataclass
class RegisteredMediaProvider:
    provider_id: str
    kind: str  # video | image | audio | transcription
    adapter: Any
    model_id: str = ""
    estimated_unit_cost_usd: float = 0.0
    rate_limit_per_minute: int = 30
    allowed_tenants: Optional[Set[str]] = None
    credentials_configured: bool = False
    provider_reachable: bool = False
    live_tested: bool = False
    last_error: Optional[str] = None


class MediaProviderRouter:
    """
    Selects replaceable media providers by capability, tenant authorization,
    cost budget, and rate limits.
    """

    def __init__(
        self,
        *,
        model_manager: Optional[Any] = None,
        model_repo: Optional[Any] = None,
    ) -> None:
        self.model_manager = model_manager
        self.model_repo = model_repo
        self._providers: Dict[Tuple[str, str], RegisteredMediaProvider] = {}
        self._rate_windows: Dict[Tuple[str, str], List[float]] = {}

    def register_provider(self, entry: RegisteredMediaProvider) -> None:
        self._providers[(entry.kind.lower(), entry.provider_id.lower())] = entry

    def list_status(self, *, tenant_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for (kind, pid), entry in sorted(self._providers.items()):
            if entry.allowed_tenants is not None and tenant_id not in entry.allowed_tenants:
                continue
            has_cred = entry.credentials_configured or bool(
                resolve_media_provider_credential(
                    tenant_id=tenant_id,
                    provider_id=pid,
                    model_manager=self.model_manager,
                    model_repo=self.model_repo,
                )
            )
            caps_obj = getattr(entry.adapter, "capabilities", None)
            caps_dict = dict(caps_obj.__dict__) if caps_obj is not None and hasattr(caps_obj, "__dict__") else {}
            out.append({
                "provider_id": entry.provider_id,
                "kind": kind,
                "model_id": entry.model_id,
                "adapter_implemented": True,
                "offline_tested": True,
                "credentials_configured": has_cred,
                "provider_reachable": bool(entry.provider_reachable),
                "live_tested": bool(entry.live_tested),
                "supported_capabilities": caps_dict,
                "rate_limit_per_minute": entry.rate_limit_per_minute,
                "estimated_unit_cost_usd": entry.estimated_unit_cost_usd,
                "last_error": entry.last_error,
            })
        return out

    def select_provider(
        self,
        *,
        tenant_id: str,
        kind: str,
        provider_id: Optional[str] = None,
        max_cost_usd: Optional[float] = None,
        require_credentials: bool = False,
    ) -> RegisteredMediaProvider:
        norm_kind = kind.strip().lower()
        candidates = [
            entry
            for (k, _), entry in self._providers.items()
            if k == norm_kind
            and (provider_id is None or entry.provider_id.lower() == provider_id.strip().lower())
        ]
        if not candidates:
            raise MediaProviderError(f"No '{norm_kind}' media provider adapter registered" + (f" for '{provider_id}'." if provider_id else "."))

        entry = candidates[0]
        if entry.allowed_tenants is not None and tenant_id not in entry.allowed_tenants:
            raise MediaProviderSecurityError(
                f"Tenant '{tenant_id}' is not authorized to use provider '{entry.provider_id}'."
            )

        if max_cost_usd is not None and entry.estimated_unit_cost_usd > max_cost_usd:
            raise MediaProviderCostLimitError(
                f"Provider '{entry.provider_id}' estimated cost ${entry.estimated_unit_cost_usd:.4f} "
                f"exceeds budget ${max_cost_usd:.4f}."
            )

        if require_credentials and not entry.credentials_configured:
            cred = resolve_media_provider_credential(
                tenant_id=tenant_id,
                provider_id=entry.provider_id,
                model_manager=self.model_manager,
                model_repo=self.model_repo,
            )
            if not cred:
                raise MediaProviderSecurityError(
                    f"No authorized credentials configured for provider '{entry.provider_id}' (tenant '{tenant_id}')."
                )

        # Sliding-window per-tenant rate limit
        now = time.time()
        rk = (tenant_id, f"{norm_kind}:{entry.provider_id}")
        window = [ts for ts in self._rate_windows.get(rk, []) if now - ts < 60.0]
        if len(window) >= entry.rate_limit_per_minute:
            raise MediaProviderRateLimitError(
                f"Rate limit exceeded for tenant '{tenant_id}' on provider '{entry.provider_id}'."
            )
        window.append(now)
        self._rate_windows[rk] = window
        return entry

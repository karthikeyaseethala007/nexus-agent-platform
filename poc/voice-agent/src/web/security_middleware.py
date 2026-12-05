"""
FastAPI Ingress Security Middleware, Trusted Proxy Reconstruction & Tenant Authorization.
Phase 3B.2 P0.1 Security Implementation.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, status

from src.core.auth import (
    AuthenticatedPrincipal,
    AuthenticationBoundaryNotConfiguredError,
    AuthenticationError,
    AuthenticationInfrastructureError,
    CrossTenantPrincipalError,
    InsufficientPrincipalPermissionError,
    InvalidPrincipalTokenError,
)

logger = logging.getLogger("nexus.web.security")


@dataclass(frozen=True)
class TrustedProxyConfig:
    """Strict allowlist of reverse-proxy IPs/CIDRs permitted to supply X-Forwarded-* headers."""

    trusted_cidrs: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        parsed = []
        for entry in self.trusted_cidrs:
            cleaned = entry.strip()
            if not cleaned:
                continue
            parsed.append(ipaddress.ip_network(cleaned, strict=False))
        object.__setattr__(self, "_networks", tuple(parsed))

    def is_trusted_peer(self, client_ip: Optional[str]) -> bool:
        if not client_ip or not getattr(self, "_networks", ()):
            return False
        try:
            addr = ipaddress.ip_address(client_ip.strip())
        except ValueError:
            return False
        return any(addr in net for net in self._networks)

    def flat_entries(self) -> List[str]:
        return list(self.trusted_cidrs)


def extract_client_ip(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


def reconstruct_external_url(
    request: Request,
    proxy_config: TrustedProxyConfig,
) -> str:
    """
    Reconstructs canonical external request URL from X-Forwarded-Proto/Host ONLY when
    the immediate socket peer is listed in `proxy_config.trusted_cidrs`.
    Rejects/ignores forwarded headers from untrusted peers.
    """
    raw_url = str(request.url)
    peer_ip = extract_client_ip(request)
    headers_lower = {k.lower(): v for k, v in request.headers.items()}

    has_forwarded = "x-forwarded-proto" in headers_lower or "x-forwarded-host" in headers_lower
    if not has_forwarded:
        return raw_url

    if not proxy_config.is_trusted_peer(peer_ip):
        logger.warning(
            "SECURITY: Untrusted peer '%s' supplied X-Forwarded-* headers; ignoring forwarded headers.",
            peer_ip,
        )
        return raw_url

    proto = headers_lower.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    host = headers_lower.get("x-forwarded-host", "").split(",")[0].strip()
    if proto not in ("http", "https", "ws", "wss") or not host or any(c.isspace() for c in host):
        return raw_url

    parsed = urlparse(raw_url)
    suffix = parsed.path or "/"
    if parsed.query:
        suffix = f"{suffix}?{parsed.query}"
    return f"{proto}://{host}{suffix}"


def extract_bearer_token_from_request(request: Request) -> str:
    """
    Extracts bearer token strictly from Authorization / X-Nexus-Auth headers.
    Rejects query-parameter auth and missing headers (HTTP 401).
    """
    if "auth_token" in request.query_params or "token" in request.query_params:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error_code": "ERR_QUERY_AUTH_FORBIDDEN",
                "message": "Query-parameter authentication is disabled. Supply Authorization: Bearer <jwt>.",
            },
        )

    auth_header = request.headers.get("authorization", "")
    nexus_header = request.headers.get("x-nexus-auth", "")

    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    elif nexus_header.strip():
        return nexus_header.strip()

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "error_code": "ERR_MISSING_TOKEN",
            "message": "Authenticated Bearer JWT is required.",
        },
    )


def map_auth_exception_to_http(exc: AuthenticationError) -> HTTPException:
    if isinstance(exc, (AuthenticationBoundaryNotConfiguredError, AuthenticationInfrastructureError)):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "ERR_AUTH_UNAVAILABLE", "message": str(exc)},
        )
    if isinstance(exc, (CrossTenantPrincipalError, InsufficientPrincipalPermissionError)):
        code = "ERR_TENANT_MISMATCH" if isinstance(exc, CrossTenantPrincipalError) else "ERR_FORBIDDEN"
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": code, "message": str(exc)},
        )
    if isinstance(exc, InvalidPrincipalTokenError):
        return HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "ERR_INVALID_TOKEN", "message": str(exc)},
        )
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"error_code": "ERR_AUTH_FAILED", "message": str(exc)},
    )


def enforce_tenant_match(principal: AuthenticatedPrincipal, requested_tenant_id: Optional[str]) -> str:
    """Zero Client Trust Rule: rejects conflicting caller-supplied tenant_id with HTTP 403."""
    if requested_tenant_id is not None and requested_tenant_id.strip() != principal.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ERR_TENANT_MISMATCH",
                "message": (
                    f"Caller-supplied tenant_id '{requested_tenant_id}' does not match "
                    f"authenticated tenant '{principal.tenant_id}'."
                ),
            },
        )
    return principal.tenant_id


def make_principal_dependency(
    authenticator_getter: Callable[[], Any],
    required_permission: Optional[str] = None,
    required_any_permission: Optional[Tuple[str, ...]] = None,
) -> Callable[..., Tuple[AuthenticatedPrincipal, str]]:
    """Builds a FastAPI dependency verifying JWT principal + permissions + query tenant_id."""

    def _dependency(request: Request) -> Tuple[AuthenticatedPrincipal, str]:
        authenticator = authenticator_getter()
        if authenticator is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error_code": "ERR_AUTH_NOT_CONFIGURED",
                    "message": "Authentication boundary is not configured; failing closed.",
                },
            )
        raw_token = extract_bearer_token_from_request(request)
        try:
            principal = authenticator.verify_token(
                raw_token,
                required_permission=required_permission,
                required_any_permission=required_any_permission,
            )
        except AuthenticationError as exc:
            raise map_auth_exception_to_http(exc) from exc

        query_tid = request.query_params.get("tenant_id")
        if query_tid is not None:
            enforce_tenant_match(principal, query_tid)
        return principal, raw_token

    return _dependency


def verify_internal_metrics_auth(request: Request, expected_token: Optional[str]) -> None:
    """Optional defense-in-depth bearer check for internal :9090 metrics listener."""
    if not expected_token:
        return
    auth_header = request.headers.get("authorization", "")
    import hmac
    presented = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    if not presented or not hmac.compare_digest(presented, expected_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "ERR_METRICS_UNAUTHORIZED", "message": "Invalid metrics scrape credential."},
        )

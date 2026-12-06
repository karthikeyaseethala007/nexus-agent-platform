"""
Authenticated Principal & Cryptographic Token Verification Boundary.
Phase 3B.2 Implementation (DEC-003: Keycloak OIDC/JWKS RS256 + Redis JTI Revocation).

Provides:
- Immutable AuthenticatedPrincipal derived exclusively from verified cryptographic tokens.
- PrincipalAuthenticator supporting pinned HS256 (internal S256/tool approvals) with strict claims.
- OIDCPrincipalAuthenticator supporting Keycloak OIDC/JWKS RS256, JWKS caching + rotation,
  fail-closed outage behavior, strict `tenant_id` claim enforcement (never accepts `tid`),
  `nbf`/clock-skew validation, max TTL enforcement, and Redis-backed `jti` revocation.
- Fail closed on missing auth boundaries, unapproved algorithms, or revocation store outages.
"""

from __future__ import annotations

import abc
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

try:
    import jwt
    from jwt import InvalidTokenError, PyJWK
except ImportError:
    jwt = None  # type: ignore
    InvalidTokenError = Exception  # type: ignore
    PyJWK = None  # type: ignore

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore

try:
    import redis
except ImportError:
    redis = None  # type: ignore

logger = logging.getLogger("nexus.auth")

MIN_SIGNING_KEY_BYTES = 32
DEFAULT_ISSUER = "nexus-auth"
DEFAULT_AUDIENCE = "nexus-tool-execution"
DEFAULT_ALGORITHM = "HS256"

DEFAULT_OIDC_AUDIENCE = "nexus-api"
DEFAULT_OIDC_ALGORITHM = "RS256"
DEFAULT_TENANT_CLAIM = "tenant_id"
MAX_ALLOWED_CLOCK_SKEW_SEC = 5.0
DEFAULT_MAX_TOKEN_TTL_SEC = 3600.0

_FORBIDDEN_KEY_MARKERS = (
    "replace_with_",
    "<inject_",
    "changeme",
    "disabled_in_production",
)


class AuthenticationError(Exception):
    """Base exception for authentication and authorization boundary failures."""


class AuthenticationBoundaryNotConfiguredError(AuthenticationError):
    """Raised when no cryptographic authentication boundary is configured (fails closed)."""


class AuthenticationInfrastructureError(AuthenticationError):
    """Raised when required auth infrastructure (JWKS or Redis JTI store) is unavailable."""


class OIDCJWKSUnavailableError(AuthenticationInfrastructureError):
    """Raised when OIDC JWKS keys cannot be fetched or cached keys have expired."""


class InvalidPrincipalTokenError(AuthenticationError):
    """Raised when a principal token is missing, malformed, unsigned, forged, or expired."""


class RevokedPrincipalTokenError(InvalidPrincipalTokenError):
    """Raised when a verified JWT `jti` has been explicitly revoked."""


class CrossTenantPrincipalError(AuthenticationError):
    """Raised when an authenticated principal attempts an action outside its bound tenant scope."""


class InsufficientPrincipalPermissionError(AuthenticationError):
    """Raised when an authenticated principal lacks the required permission for the operation."""


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """
    Verified immutable identity derived strictly from a cryptographic authentication boundary.
    Do not instantiate directly from unverified user input.
    """

    principal_id: str
    tenant_id: str
    roles: Tuple[str, ...]
    permissions: Tuple[str, ...]
    token_jti: str
    issuer: str
    issued_at: float
    expires_at: float
    auth_method: str


# ---------------------------------------------------------------------------
# JTI Revocation Stores (Redis + Explicit Test/Unit Store)
# ---------------------------------------------------------------------------

class JTIRevocationStore(abc.ABC):
    """Interface for durable/distributed JWT `jti` revocation checks."""

    @abc.abstractmethod
    def is_revoked(self, jti: str) -> bool:
        """Returns True if `jti` is revoked; raises AuthenticationInfrastructureError on store error."""

    @abc.abstractmethod
    def revoke_jti(self, jti: str, expires_at: float) -> None:
        """Marks `jti` revoked until at least `expires_at` epoch seconds."""

    @abc.abstractmethod
    def health_check(self) -> bool:
        """Checks store availability without mutating state."""


class InMemoryJTIRevocationStore(JTIRevocationStore):
    """Thread-safe in-memory JTI revocation store for isolated unit/ASGI tests only."""

    def __init__(self, simulate_outage: bool = False):
        self._lock = threading.Lock()
        self._revoked: Dict[str, float] = {}
        self.simulate_outage = simulate_outage

    def is_revoked(self, jti: str) -> bool:
        if self.simulate_outage:
            raise AuthenticationInfrastructureError("Simulated revocation store outage (fail closed).")
        now = time.time()
        with self._lock:
            exp = self._revoked.get(jti)
            if exp is None:
                return False
            if exp < now:
                del self._revoked[jti]
                return False
            return True

    def revoke_jti(self, jti: str, expires_at: float) -> None:
        if self.simulate_outage:
            raise AuthenticationInfrastructureError("Simulated revocation store outage (fail closed).")
        with self._lock:
            self._revoked[jti] = float(expires_at)

    def health_check(self) -> bool:
        return not self.simulate_outage


class RedisJTIRevocationStore(JTIRevocationStore):
    """Redis-backed distributed JTI revocation list enforcing fail-closed availability."""

    def __init__(
        self,
        redis_url: Optional[str] = None,
        redis_client: Optional[Any] = None,
        key_prefix: str = "nexus:auth:revoked_jti:",
        socket_timeout_sec: float = 2.0,
    ):
        if redis_client is None:
            if redis is None:
                raise AuthenticationInfrastructureError("redis package is required for RedisJTIRevocationStore.")
            target_url = (redis_url or os.environ.get("NEXUS_REDIS_URL") or "").strip()
            if not target_url:
                raise AuthenticationBoundaryNotConfiguredError(
                    "NEXUS_REDIS_URL is required for RedisJTIRevocationStore."
                )
            self._client = redis.Redis.from_url(
                target_url,
                socket_timeout=socket_timeout_sec,
                socket_connect_timeout=socket_timeout_sec,
                decode_responses=True,
            )
        else:
            self._client = redis_client
        self._key_prefix = key_prefix

    def _key(self, jti: str) -> str:
        return f"{self._key_prefix}{jti}"

    def is_revoked(self, jti: str) -> bool:
        try:
            return bool(self._client.exists(self._key(jti)))
        except Exception as exc:
            raise AuthenticationInfrastructureError(
                f"Redis JTI revocation check failed; failing closed: {type(exc).__name__}"
            ) from exc

    def revoke_jti(self, jti: str, expires_at: float) -> None:
        ttl = max(1, int(expires_at - time.time()) + 60)
        try:
            self._client.setex(self._key(jti), ttl, "1")
        except Exception as exc:
            raise AuthenticationInfrastructureError(
                f"Redis JTI revocation write failed; failing closed: {type(exc).__name__}"
            ) from exc

    def health_check(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False


# ---------------------------------------------------------------------------
# JWKS Resolver (Keycloak OIDC RS256)
# ---------------------------------------------------------------------------

class JWKSKeyResolver:
    """
    Caches OIDC JWKS public keys, handles `kid` rotation safely, and fails closed
    when IdP endpoints are unavailable past the bounded outage grace period.
    """

    def __init__(
        self,
        jwks_url: str,
        cache_ttl_sec: float = 300.0,
        outage_grace_sec: float = 300.0,
        refresh_cooldown_sec: float = 10.0,
        request_timeout_sec: float = 5.0,
        http_client: Optional[Any] = None,
    ):
        if httpx is None and http_client is None:
            raise ImportError("httpx package is required for JWKSKeyResolver.")
        if not jwks_url or not jwks_url.strip():
            raise AuthenticationBoundaryNotConfiguredError("jwks_url must be configured for OIDC authentication.")
        cleaned_jwks = jwks_url.strip()
        if not (cleaned_jwks.startswith("https://") or cleaned_jwks.startswith("http://")):
            raise AuthenticationBoundaryNotConfiguredError("jwks_url must use http:// or https:// scheme.")
        self.jwks_url = cleaned_jwks
        self.cache_ttl_sec = float(cache_ttl_sec)
        self.outage_grace_sec = float(outage_grace_sec)
        self.refresh_cooldown_sec = float(refresh_cooldown_sec)
        self.request_timeout_sec = float(request_timeout_sec)
        self._http_client = http_client

        self._lock = threading.Lock()
        self._keys_by_kid: Dict[str, Any] = {}
        self._last_fetched_at: float = 0.0
        self._last_refresh_attempt_at: float = 0.0

    _MAX_RESPONSE_BYTES = 256 * 1024

    @staticmethod
    def _read_bounded_jwks_response(resp: Any, max_bytes: int) -> Dict[str, Any]:
        if getattr(resp, "history", None) or (300 <= getattr(resp, "status_code", 200) < 400):
            raise ValueError("JWKS endpoint redirects are prohibited.")
        resp.raise_for_status()
        headers = getattr(resp, "headers", None)
        if headers is not None:
            cl = headers.get("content-length") or headers.get("Content-Length")
            if cl is not None:
                try:
                    if int(cl) > max_bytes:
                        raise ValueError(f"JWKS response exceeded {max_bytes} bytes limit.")
                except ValueError as exc:
                    if "exceeded" in str(exc):
                        raise
        if hasattr(resp, "iter_bytes"):
            chunks = []
            total = 0
            try:
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"JWKS response exceeded {max_bytes} bytes limit.")
                    chunks.append(chunk)
            finally:
                if hasattr(resp, "close"):
                    resp.close()
            return json.loads(b"".join(chunks).decode("utf-8"))
        content = getattr(resp, "content", None)
        if isinstance(content, (bytes, bytearray)) and len(content) > max_bytes:
            raise ValueError(f"JWKS response exceeded {max_bytes} bytes limit.")
        return resp.json()

    def _fetch_jwks(self) -> Dict[str, Any]:
        max_bytes = getattr(self, "max_response_bytes", self._MAX_RESPONSE_BYTES)
        if self._http_client is not None:
            if getattr(self._http_client, "follow_redirects", None) is True:
                raise ValueError("Injected JWKS http_client must not follow redirects.")
            if hasattr(self._http_client, "stream"):
                stream_kwargs: Dict[str, Any] = {"timeout": self.request_timeout_sec}
                if httpx is not None and isinstance(self._http_client, httpx.Client):
                    stream_kwargs["follow_redirects"] = False
                with self._http_client.stream("GET", self.jwks_url, **stream_kwargs) as resp:
                    payload = self._read_bounded_jwks_response(resp, max_bytes)
            else:
                get_kwargs: Dict[str, Any] = {"timeout": self.request_timeout_sec}
                if httpx is not None and isinstance(self._http_client, httpx.Client):
                    get_kwargs["follow_redirects"] = False
                resp = self._http_client.get(self.jwks_url, **get_kwargs)
                payload = self._read_bounded_jwks_response(resp, max_bytes)
        else:
            with httpx.Client(timeout=self.request_timeout_sec, follow_redirects=False) as client:
                with client.stream("GET", self.jwks_url) as resp:
                    payload = self._read_bounded_jwks_response(resp, max_bytes)

        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list) or not raw_keys:
            raise OIDCJWKSUnavailableError("OIDC JWKS response missing non-empty 'keys' list.")

        parsed: Dict[str, Any] = {}
        for jwk_dict in raw_keys:
            if not isinstance(jwk_dict, dict):
                continue
            kid = jwk_dict.get("kid")
            if not kid or not isinstance(kid, str):
                continue
            parsed[kid] = PyJWK.from_dict(jwk_dict).key
        if not parsed:
            raise OIDCJWKSUnavailableError("OIDC JWKS response contained zero usable keys with 'kid'.")
        return parsed

    def _refresh_locked(self, now: float, force: bool = False) -> None:
        if force and (now - self._last_refresh_attempt_at) < self.refresh_cooldown_sec:
            if self._keys_by_kid and (now - self._last_fetched_at) <= (self.cache_ttl_sec + self.outage_grace_sec):
                return
            raise OIDCJWKSUnavailableError("JWKS refresh throttled and no usable cached key matches token.")

        self._last_refresh_attempt_at = now
        try:
            fetched = self._fetch_jwks()
            self._keys_by_kid = fetched
            self._last_fetched_at = now
        except Exception as exc:
            within_grace = bool(
                self._keys_by_kid
                and (now - self._last_fetched_at) <= (self.cache_ttl_sec + self.outage_grace_sec)
            )
            if within_grace and not force:
                logger.warning("OIDC JWKS endpoint unreachable; serving cached keys within bounded grace window.")
                return
            raise OIDCJWKSUnavailableError(
                f"OIDC JWKS unavailable and no valid cached key within grace window: {type(exc).__name__}"
            ) from exc

    def get_signing_key(self, kid: Optional[str]) -> Any:
        if not kid or not isinstance(kid, str) or not kid.strip():
            raise InvalidPrincipalTokenError("OIDC JWT header missing required 'kid'.")
        now = time.time()
        with self._lock:
            cache_fresh = bool(self._keys_by_kid and (now - self._last_fetched_at) < self.cache_ttl_sec)
            if not cache_fresh:
                self._refresh_locked(now, force=False)
            key = self._keys_by_kid.get(kid)
            if key is None:
                # Unknown kid: trigger one rate-limited refresh for key rotation
                self._refresh_locked(now, force=True)
                key = self._keys_by_kid.get(kid)
            if key is None:
                raise InvalidPrincipalTokenError(f"Signing key 'kid={kid}' not present in active JWKS.")
            return key

    def health_check(self) -> bool:
        try:
            with self._lock:
                self._refresh_locked(time.time(), force=False)
            return bool(self._keys_by_kid)
        except Exception:
            return False


# ---------------------------------------------------------------------------
# Shared Claim Validation & Authenticators
# ---------------------------------------------------------------------------

def _validate_algorithm_header(token: str, allowed_algorithms: Tuple[str, ...]) -> str:
    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise InvalidPrincipalTokenError(f"Malformed JWT header: {exc}") from exc

    alg = header.get("alg")
    if not isinstance(alg, str) or not alg.strip() or alg.lower() == "none":
        raise InvalidPrincipalTokenError("JWT algorithm missing or forbidden ('none').")
    if alg not in allowed_algorithms:
        raise InvalidPrincipalTokenError(
            f"JWT algorithm '{alg}' rejected; permitted algorithms: {allowed_algorithms}."
        )
    return alg


def _build_verified_principal(
    claims: Dict[str, Any],
    auth_method: str,
    leeway_seconds: float,
    max_ttl_seconds: float,
    expected_tenant_id: Optional[str],
    required_permission: Optional[str],
    required_any_permission: Optional[Tuple[str, ...]],
    revocation_store: Optional[JTIRevocationStore],
) -> AuthenticatedPrincipal:
    now = time.time()

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise InvalidPrincipalTokenError("Principal token 'sub' claim must be a non-empty string.")

    # Strict canonical tenant_id enforcement (DEC-003): NEVER accept `tid` as an alternative.
    if "tenant_id" not in claims:
        raise InvalidPrincipalTokenError("Principal token missing canonical 'tenant_id' claim ('tid' is not accepted).")
    token_tenant = claims.get("tenant_id")
    if not isinstance(token_tenant, str) or not token_tenant.strip():
        raise InvalidPrincipalTokenError("Principal token 'tenant_id' claim must be a non-empty string.")
    if "tid" in claims and claims.get("tid") != token_tenant:
        raise InvalidPrincipalTokenError("Conflicting 'tid' and canonical 'tenant_id' claims rejected.")

    jti = claims.get("jti")
    if not isinstance(jti, str) or not jti.strip():
        raise InvalidPrincipalTokenError("Principal token 'jti' claim must be a non-empty string.")

    try:
        iat = float(claims["iat"])
        exp = float(claims["exp"])
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidPrincipalTokenError("Principal token 'iat'/'exp' must be numeric timestamps.") from exc

    if iat > (now + leeway_seconds):
        raise InvalidPrincipalTokenError("Principal token 'iat' is in the future beyond clock skew tolerance.")
    if (exp - iat) > max_ttl_seconds:
        raise InvalidPrincipalTokenError(
            f"Principal token lifetime ({exp - iat:.0f}s) exceeds maximum allowed ({max_ttl_seconds:.0f}s)."
        )

    raw_perms = claims.get("permissions")
    if not isinstance(raw_perms, list) or not all(isinstance(p, str) and p.strip() for p in raw_perms):
        raise InvalidPrincipalTokenError("Principal token 'permissions' claim must be a list of non-empty strings.")
    raw_roles = claims.get("roles", [])
    if not isinstance(raw_roles, list) or not all(isinstance(r, str) for r in raw_roles):
        raise InvalidPrincipalTokenError("Principal token 'roles' claim must be a list of strings.")

    if revocation_store is not None and revocation_store.is_revoked(jti.strip()):
        raise RevokedPrincipalTokenError(f"Principal token 'jti={jti}' has been revoked.")

    clean_tenant = token_tenant.strip()
    if expected_tenant_id is not None and clean_tenant != expected_tenant_id:
        raise CrossTenantPrincipalError(
            f"Principal '{sub}' is scoped to tenant '{clean_tenant}' and cannot act on tenant '{expected_tenant_id}'."
        )

    perms_tuple = tuple(p.strip() for p in raw_perms)
    if required_permission and required_permission not in perms_tuple:
        raise InsufficientPrincipalPermissionError(
            f"Principal '{sub}' lacks required permission '{required_permission}'."
        )
    if required_any_permission and not any(p in perms_tuple for p in required_any_permission):
        raise InsufficientPrincipalPermissionError(
            f"Principal '{sub}' lacks any of required permissions {required_any_permission}."
        )

    return AuthenticatedPrincipal(
        principal_id=sub.strip(),
        tenant_id=clean_tenant,
        roles=tuple(raw_roles),
        permissions=perms_tuple,
        token_jti=jti.strip(),
        issuer=str(claims["iss"]),
        issued_at=iat,
        expires_at=exp,
        auth_method=auth_method,
    )


class PrincipalAuthenticator:
    """
    Cryptographic JWT token verifier for internal tool execution, approval, rejection, and cancellation.

    Design Contract:
    - Strictly a VERIFIER: pins symmetric HS256 (or configured allowlist) and rejects alg=none/confusion.
    - Requires claims: sub, tenant_id, permissions, exp, iat, jti, iss, aud (+ nbf if present/required).
    - Fails closed if NEXUS_JWT_SIGNING_KEY / signing_key is absent, placeholder, or < 32 bytes.
    """

    def __init__(
        self,
        signing_key: Optional[str | bytes] = None,
        issuer: str = DEFAULT_ISSUER,
        audience: str = DEFAULT_AUDIENCE,
        algorithm: str = DEFAULT_ALGORITHM,
        allowed_algorithms: Optional[Sequence[str]] = None,
        leeway_seconds: float = MAX_ALLOWED_CLOCK_SKEW_SEC,
        max_ttl_seconds: float = DEFAULT_MAX_TOKEN_TTL_SEC,
        require_nbf: bool = False,
        revocation_store: Optional[JTIRevocationStore] = None,
    ):
        if jwt is None:
            raise ImportError("PyJWT package is required for PrincipalAuthenticator")

        raw_key = signing_key if signing_key is not None else os.environ.get("NEXUS_JWT_SIGNING_KEY")
        if raw_key is None:
            raise AuthenticationBoundaryNotConfiguredError(
                "No authentication boundary configured (NEXUS_JWT_SIGNING_KEY is absent). "
                "Human approvals and principal-bound actions fail closed."
            )

        if isinstance(raw_key, str):
            stripped = raw_key.strip()
            lowered = stripped.lower()
            if not stripped or any(m in lowered for m in _FORBIDDEN_KEY_MARKERS):
                raise AuthenticationBoundaryNotConfiguredError(
                    "NEXUS_JWT_SIGNING_KEY is empty or contains a placeholder value. Failing closed."
                )
            key_bytes = stripped.encode("utf-8")
        else:
            key_bytes = bytes(raw_key)

        if len(key_bytes) < MIN_SIGNING_KEY_BYTES:
            raise AuthenticationBoundaryNotConfiguredError(
                f"Signing key must be at least {MIN_SIGNING_KEY_BYTES} bytes, got {len(key_bytes)} bytes."
            )

        if leeway_seconds < 0 or leeway_seconds > MAX_ALLOWED_CLOCK_SKEW_SEC:
            raise ValueError(f"leeway_seconds must be within [0, {MAX_ALLOWED_CLOCK_SKEW_SEC}].")

        self._signing_key = key_bytes
        self.issuer = issuer
        self.audience = audience
        self.algorithm = algorithm
        self.allowed_algorithms = tuple(allowed_algorithms) if allowed_algorithms else (algorithm,)
        if "none" in [a.lower() for a in self.allowed_algorithms]:
            raise ValueError("Algorithm 'none' cannot be permitted.")
        self.leeway_seconds = float(leeway_seconds)
        self.max_ttl_seconds = float(max_ttl_seconds)
        self.require_nbf = require_nbf
        self.revocation_store = revocation_store

    @classmethod
    def from_env_optional(
        cls,
        issuer: str = DEFAULT_ISSUER,
        audience: str = DEFAULT_AUDIENCE,
        algorithm: str = DEFAULT_ALGORITHM,
        revocation_store: Optional[JTIRevocationStore] = None,
    ) -> Optional["PrincipalAuthenticator"]:
        """
        Returns configured HS256 PrincipalAuthenticator ONLY in explicit non-strict environments
        (development/test) when NEXUS_JWT_SIGNING_KEY is present.
        Strictly prohibited in staging or production (DEC-003).
        """
        env = (os.environ.get("NEXUS_ENV") or os.environ.get("ENVIRONMENT") or "").strip().lower()
        if env in ("staging", "production", "prod"):
            if (os.environ.get("NEXUS_JWT_SIGNING_KEY") or "").strip():
                raise AuthenticationBoundaryNotConfiguredError(
                    "HS256 NEXUS_JWT_SIGNING_KEY fallback is prohibited in staging/production; configure OIDC/JWKS RS256."
                )
            return None
        raw = os.environ.get("NEXUS_JWT_SIGNING_KEY")
        if not raw or not raw.strip():
            return None
        return cls(
            signing_key=raw,
            issuer=issuer,
            audience=audience,
            algorithm=algorithm,
            revocation_store=revocation_store,
        )

    def verify_token(
        self,
        token: Optional[str],
        expected_tenant_id: Optional[str] = None,
        required_permission: Optional[str] = None,
        required_any_permission: Optional[Tuple[str, ...]] = None,
    ) -> AuthenticatedPrincipal:
        if not token or not isinstance(token, str) or not token.strip():
            raise InvalidPrincipalTokenError("Authentication token is required and must be a non-empty string.")

        clean_tok = token.strip()
        alg = _validate_algorithm_header(clean_tok, self.allowed_algorithms)
        required_claims = ["sub", "tenant_id", "permissions", "exp", "iat", "jti", "iss", "aud"]
        if self.require_nbf:
            required_claims.append("nbf")

        try:
            claims = jwt.decode(
                clean_tok,
                self._signing_key,
                algorithms=list(self.allowed_algorithms),
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={
                    "require": required_claims,
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except InvalidTokenError as exc:
            raise InvalidPrincipalTokenError(f"Principal token verification failed: {exc}") from exc

        return _build_verified_principal(
            claims=claims,
            auth_method=f"jwt_{alg.lower()}",
            leeway_seconds=self.leeway_seconds,
            max_ttl_seconds=self.max_ttl_seconds,
            expected_tenant_id=expected_tenant_id,
            required_permission=required_permission,
            required_any_permission=required_any_permission,
            revocation_store=self.revocation_store,
        )


class OIDCPrincipalAuthenticator:
    """
    Keycloak OIDC / JWKS RS256 Authenticator (DEC-003).

    Enforces:
    - Strict RS256 pinning (or explicitly approved allowlist; no alg=none or HS256 downgrade).
    - Required `sub`, `tenant_id`, `jti`, `exp`, `iat`, `nbf`, `iss`, `aud`, `permissions`.
    - No fallback to `tid` claim.
    - Bounded clock skew (<= 5s) and max token TTL enforcement.
    - Mandatory Redis-backed `jti` revocation lookup (fails closed if outage when required).
    """

    def __init__(
        self,
        issuer: str,
        jwks_resolver: JWKSKeyResolver,
        audience: str = DEFAULT_OIDC_AUDIENCE,
        allowed_algorithms: Tuple[str, ...] = (DEFAULT_OIDC_ALGORITHM,),
        leeway_seconds: float = MAX_ALLOWED_CLOCK_SKEW_SEC,
        max_ttl_seconds: float = DEFAULT_MAX_TOKEN_TTL_SEC,
        revocation_store: Optional[JTIRevocationStore] = None,
        require_revocation_store: bool = True,
    ):
        if jwt is None:
            raise ImportError("PyJWT package is required for OIDCPrincipalAuthenticator")
        if not issuer or not issuer.strip():
            raise AuthenticationBoundaryNotConfiguredError("OIDC issuer URL must be configured.")
        if leeway_seconds < 0 or leeway_seconds > MAX_ALLOWED_CLOCK_SKEW_SEC:
            raise ValueError(f"leeway_seconds must be within [0, {MAX_ALLOWED_CLOCK_SKEW_SEC}].")
        if any(a.lower() == "none" or a.upper().startswith("HS") for a in allowed_algorithms):
            raise ValueError("Symmetric HMAC or 'none' algorithms are prohibited on OIDC JWKS boundary.")

        self.issuer = issuer.strip()
        self.jwks_resolver = jwks_resolver
        self.audience = audience.strip()
        self.allowed_algorithms = allowed_algorithms
        self.leeway_seconds = float(leeway_seconds)
        self.max_ttl_seconds = float(max_ttl_seconds)
        self.revocation_store = revocation_store
        self.require_revocation_store = require_revocation_store

    def verify_token(
        self,
        token: Optional[str],
        expected_tenant_id: Optional[str] = None,
        required_permission: Optional[str] = None,
        required_any_permission: Optional[Tuple[str, ...]] = None,
    ) -> AuthenticatedPrincipal:
        if not token or not isinstance(token, str) or not token.strip():
            raise InvalidPrincipalTokenError("Authentication token is required and must be a non-empty string.")

        if self.require_revocation_store and self.revocation_store is None:
            raise AuthenticationInfrastructureError(
                "JTI revocation infrastructure is not configured; OIDC route fails closed."
            )

        clean_tok = token.strip()
        alg = _validate_algorithm_header(clean_tok, self.allowed_algorithms)
        try:
            header = jwt.get_unverified_header(clean_tok)
        except InvalidTokenError as exc:
            raise InvalidPrincipalTokenError(f"Malformed JWT header: {exc}") from exc

        signing_key = self.jwks_resolver.get_signing_key(header.get("kid"))

        try:
            claims = jwt.decode(
                clean_tok,
                signing_key,
                algorithms=list(self.allowed_algorithms),
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={
                    "require": ["sub", "tenant_id", "permissions", "exp", "iat", "nbf", "jti", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except InvalidTokenError as exc:
            raise InvalidPrincipalTokenError(f"OIDC token verification failed: {exc}") from exc

        return _build_verified_principal(
            claims=claims,
            auth_method=f"oidc_{alg.lower()}",
            leeway_seconds=self.leeway_seconds,
            max_ttl_seconds=self.max_ttl_seconds,
            expected_tenant_id=expected_tenant_id,
            required_permission=required_permission,
            required_any_permission=required_any_permission,
            revocation_store=self.revocation_store,
        )


def build_oidc_authenticator_from_env(
    revocation_store: Optional[JTIRevocationStore] = None,
    http_client: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[OIDCPrincipalAuthenticator]:
    """Builds Keycloak OIDC/JWKS authenticator from canonical NEXUS_OIDC_* environment vars."""
    source_env = env if env is not None else os.environ
    issuer = (source_env.get("NEXUS_OIDC_ISSUER") or "").strip()
    jwks_url = (source_env.get("NEXUS_OIDC_JWKS_URL") or "").strip()
    if not issuer and not jwks_url:
        return None
    if not issuer or not jwks_url:
        raise AuthenticationBoundaryNotConfiguredError(
            "Both NEXUS_OIDC_ISSUER and NEXUS_OIDC_JWKS_URL must be configured together."
        )
    tenant_claim = (source_env.get("NEXUS_OIDC_TENANT_CLAIM") or DEFAULT_TENANT_CLAIM).strip()
    if tenant_claim != DEFAULT_TENANT_CLAIM:
        raise AuthenticationBoundaryNotConfiguredError(
            f"DEC-003 violation: canonical tenant claim must be '{DEFAULT_TENANT_CLAIM}', got '{tenant_claim}'."
        )
    raw_algs = (source_env.get("NEXUS_OIDC_ALLOWED_ALGORITHMS") or DEFAULT_OIDC_ALGORITHM).strip()
    allowed_algorithms = tuple(a.strip().upper() for a in raw_algs.split(",") if a.strip())
    audience = (source_env.get("NEXUS_OIDC_AUDIENCE") or DEFAULT_OIDC_AUDIENCE).strip()
    resolver = JWKSKeyResolver(jwks_url=jwks_url, http_client=http_client)
    store = revocation_store
    redis_url = (source_env.get("NEXUS_REDIS_URL") or "").strip()
    if store is None and redis_url:
        store = RedisJTIRevocationStore(redis_url=redis_url)
    return OIDCPrincipalAuthenticator(
        issuer=issuer,
        jwks_resolver=resolver,
        audience=audience,
        allowed_algorithms=allowed_algorithms,
        revocation_store=store,
        require_revocation_store=True,
    )

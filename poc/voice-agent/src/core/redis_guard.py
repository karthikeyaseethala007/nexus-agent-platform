"""
Isolated Scratch Redis Guard for Destructive / Acceptance Testing.

Mirrors the PostgreSQL scratch-DB isolation contract in `src.core.db_config`:
- Requires explicit `NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1` opt-in.
- Enforces loopback-only host (`127.0.0.1`, `::1`, `localhost`) and dedicated scratch port `16379`.
- Blocks collisions with `NEXUS_REDIS_URL` and other runtime/production Redis env vars.
- Requires explicit `nexus:scratch_marker` key verification on the live client before any write or FLUSH.
- Never includes passwords or raw URLs in error messages.
"""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Any, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from src.core.config_recovery import _looks_like_placeholder

ISOLATED_TEST_REDIS_PORT = 16379
DESTRUCTIVE_TEST_REDIS_OPT_IN_ENV = "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS"
SCRATCH_REDIS_MARKER_KEY = "nexus:scratch_marker"
SCRATCH_REDIS_MARKER_VALUE = "NEXUS_EPHEMERAL_SCRATCH_REDIS"
_PROTECTED_REDIS_ENV_VARS = (
    "NEXUS_REDIS_URL",
    "REDIS_URL",
    "NEXUS_PROD_REDIS_URL",
    "NEXUS_STAGING_REDIS_URL",
    "LIVEKIT_REDIS_URL",
    "LIVEKIT_REDIS_ADDRESS",
    "REDIS_ADDRESS",
)
_BLOCKED_REDIS_QUERY_KEYS = frozenset(
    {"db", "host", "port", "path", "socket", "unix_socket_path", "hostname", "addr"}
)


class IsolatedRedisIdentityError(ValueError):
    """Raised when a Redis URL or target fails scratch-isolation validation."""


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return bool(ip.is_loopback)
    except ValueError:
        return False


def _normalize_host_for_compare(host: str) -> str:
    return "127.0.0.1" if _is_loopback_host(host) else (host or "").strip().lower()


def parse_redis_target(redis_url: str, *, label: str = "REDIS_URL") -> Tuple[str, int, int]:
    """Parses a Redis URL into (normalized_host, port, db_index) without leaking credentials."""
    cleaned = (redis_url or "").strip()
    if not cleaned:
        raise IsolatedRedisIdentityError(f"Missing {label}.")
    if _looks_like_placeholder(cleaned):
        raise IsolatedRedisIdentityError(f"{label} contains an unreplaced placeholder value.")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise IsolatedRedisIdentityError(f"{label} contains invalid control characters.")
    if not re.match(r"^rediss?://", cleaned, flags=re.IGNORECASE):
        raise IsolatedRedisIdentityError(f"{label} must use redis:// or rediss:// scheme.")

    parsed = urlparse(cleaned)
    netloc = parsed.netloc or ""
    if netloc.count("@") > 1 or "\\" in netloc:
        raise IsolatedRedisIdentityError(f"{label} contains malformed authority/userinfo.")
    raw_host = unquote((parsed.hostname or "").strip()).lower()
    if not raw_host:
        raise IsolatedRedisIdentityError(f"{label} is missing a hostname.")
    if "," in netloc:
        raise IsolatedRedisIdentityError(f"{label} must target a single host.")
    if parsed.query:
        qs = parse_qs(parsed.query, keep_blank_values=True)
        bad_keys = sorted(k for k in qs.keys() if k.strip().lower() in _BLOCKED_REDIS_QUERY_KEYS)
        if bad_keys:
            raise IsolatedRedisIdentityError(
                f"{label} contains prohibited query parameter(s): {', '.join(bad_keys)}."
            )
    try:
        port = parsed.port if parsed.port is not None else 6379
    except ValueError as exc:
        raise IsolatedRedisIdentityError(f"{label} contains an invalid port.") from exc

    path = (parsed.path or "").lstrip("/")
    if not path:
        db_idx = 0
    elif path.isdigit():
        db_idx = int(path)
    else:
        raise IsolatedRedisIdentityError(f"{label} contains an invalid Redis database index.")

    return _normalize_host_for_compare(raw_host), port, db_idx


def assert_isolated_test_redis_url(
    redis_url: str,
    *,
    label: str = "NEXUS_REDIS_TEST_URL",
    env: Optional[Mapping[str, str]] = None,
    require_destructive_opt_in: bool = True,
) -> str:
    """
    Validates that `redis_url` targets an isolated loopback scratch Redis on port 16379,
    requires `NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1`, and does not collide with `NEXUS_REDIS_URL`
    or other protected Redis URLs. Never includes credentials in errors.
    """
    source_env = env if env is not None else os.environ
    if require_destructive_opt_in and source_env.get(DESTRUCTIVE_TEST_REDIS_OPT_IN_ENV) != "1":
        raise IsolatedRedisIdentityError(
            f"SAFETY ABORT: {DESTRUCTIVE_TEST_REDIS_OPT_IN_ENV}=1 is required to authorize destructive Redis tests."
        )

    cleaned = (redis_url or "").strip()
    host, port, db_idx = parse_redis_target(cleaned, label=label)
    raw_host = unquote((urlparse(cleaned).hostname or "").strip()).lower()

    if not _is_loopback_host(raw_host) or port != ISOLATED_TEST_REDIS_PORT:
        raise IsolatedRedisIdentityError(
            f"SAFETY ABORT: {label} must target local loopback port {ISOLATED_TEST_REDIS_PORT} "
            f"(got host='{raw_host or 'unset'}', port={port})."
        )

    for protected_var in _PROTECTED_REDIS_ENV_VARS:
        protected_raw = (source_env.get(protected_var) or "").strip()
        if not protected_raw:
            continue
        candidate_protected = (
            protected_raw
            if re.match(r"^rediss?://", protected_raw, flags=re.IGNORECASE)
            else f"redis://{protected_raw}"
        )
        p_host, p_port, _ = parse_redis_target(candidate_protected, label=protected_var)
        if (host, port) == (p_host, p_port):
            raise IsolatedRedisIdentityError(
                f"SAFETY ABORT: {label} targets the same Redis host/port as {protected_var} "
                f"(host='{host}', port={port})."
            )

    return cleaned


def assert_scratch_redis_marker_on_client(client: Any) -> None:
    """
    Verifies on an existing Redis client that the target instance carries the explicit
    ephemeral scratch marker key (`nexus:scratch_marker`). Fails closed if absent or mismatched.
    """
    try:
        raw_val = client.get(SCRATCH_REDIS_MARKER_KEY)
    except Exception as exc:
        raise IsolatedRedisIdentityError(
            f"SAFETY ABORT: Failed to verify '{SCRATCH_REDIS_MARKER_KEY}' on target Redis "
            f"({type(exc).__name__}); refusing destructive test operations."
        ) from exc

    if isinstance(raw_val, (bytes, bytearray)):
        val = raw_val.decode("utf-8", errors="replace")
    else:
        val = raw_val
    if val != SCRATCH_REDIS_MARKER_VALUE:
        raise IsolatedRedisIdentityError(
            f"SAFETY ABORT: Target Redis lacks verified '{SCRATCH_REDIS_MARKER_KEY}' marker; "
            "refusing destructive test operations."
        )

"""
Nexus Agent Platform — Hardened FastAPI Control-Plane Server & Internal Metrics Listener.
Phase 3B.2 P0.1 Implementation (DEC-001, DEC-003, DEC-006).

Replaces the legacy BaseHTTPRequestHandler server with:
- FastAPI + Uvicorn ASGI control-plane API (`create_control_plane_app`), strictly separate
  from LiveKit SFU / voice workers.
- Default loopback bind (`127.0.0.1`); production/staging binds via `NEXUS_BIND_HOST`.
- OIDC/JWKS RS256 (Keycloak) or configured HS256 principal verification with canonical
  `tenant_id`, Redis `jti` revocation (fail closed on outage), and Zero Client Trust checks.
- Authenticated routes for LiveKit tokens, agents, model configs, tool approvals/rejections/
  cancellations, credentials metadata, voice sessions, call records, usage ledger, and admin.
- Separate internal-only Prometheus `/metrics` listener on port 9090 (`create_metrics_app`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple
from urllib.parse import parse_qs, quote, urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from livekit import api
from pydantic import BaseModel, ConfigDict, Field

from src.core.agent_config import (
    AgentConfigurationError,
    _parse_n8n_workflow_policies,
    resolve_authorized_agent_config,
)
from src.core.agent_library import AgentLibraryCatalog, AgentLibraryImporter
from src.core.agent_workspace import AgentMemoryStore, AgentTaskScheduler
from src.core.agui_adapter import AGUIEventAdapter, build_agent_workspace_snapshot
from src.core.media_providers import (
    MediaProviderCostLimitError,
    MediaProviderError,
    MediaProviderRateLimitError,
    MediaProviderRouter,
    MediaProviderSecurityError,
)
from src.core.media_workspace import IsolatedMediaCoordinator, MediaExecutionError, probe_media_capabilities
from src.core.multi_agent import (
    DelegationApprovalRequiredError,
    DelegationBudgetExceededError,
    DelegationCycleOrDepthError,
    DelegationError,
    MultiAgentOrchestrator,
    SpecialistOutput,
)
from src.core.model_persistence import (
    AgentConflictError,
    ModelPersistenceError,
    SessionOwnershipError,
    WorkerCapacityError,
    WorkerRegistryError,
    redact_agent_payload,
)
from src.tools.n8n_bridge import N8NWebhookSecurityError, validate_n8n_webhook_url
from src.core.auth import (
    AuthenticatedPrincipal,
    AuthenticationBoundaryNotConfiguredError,
    AuthenticationError,
    AuthenticationInfrastructureError,
    JTIRevocationStore,
    OIDCPrincipalAuthenticator,
    PrincipalAuthenticator,
    RedisJTIRevocationStore,
    build_oidc_authenticator_from_env,
)
from src.core.config_schema import (
    ConfigurationError,
    is_strict_environment,
    load_and_validate_runtime_config,
)
from src.core.db_config import redact_db_url
from src.core.kms import KMSUnavailableError, build_kms_provider_from_env
from src.core.observability import GLOBAL_METRICS, scrub_sensitive_string
from src.core.security import VoiceSecurityValidator
from src.speech.factory import make_speech_factories
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.carrier_edge import (
    EdgeAuthorizationError,
    InboundProvisionError,
    issue_edge_internal_worker_token,
    provision_inbound_carrier_edge_session,
)
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.telephony.sfu_fencing import (
    SfuEvictionCoordinator,
    TakeoverState,
    build_livekit_participant_identity,
    build_livekit_room_name,
    mint_worker_livekit_jwt,
)
from src.web.security_middleware import (
    TrustedProxyConfig,
    enforce_tenant_match,
    extract_client_ip,
    make_principal_dependency,
    map_auth_exception_to_http,
    reconstruct_external_url,
    verify_internal_metrics_auth,
)

logger = logging.getLogger("nexus.web.control_plane")


class _QueryTokenRedactionFilter(logging.Filter):
    """Ensures query tokens (?token=...) and bearer secrets never leak in access or app logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        scrubbed = scrub_sensitive_string(rendered)
        if scrubbed != rendered:
            record.msg = scrubbed
            record.args = ()
        return True


def install_log_redaction_filters() -> None:
    """Attaches token redaction filter to uvicorn access & nexus loggers without duplicating filters."""
    filt = _QueryTokenRedactionFilter()
    for log_name in ("uvicorn.access", "uvicorn.error", "nexus.web.control_plane", "nexus.telephony"):
        target_logger = logging.getLogger(log_name)
        if not any(isinstance(f, _QueryTokenRedactionFilter) for f in target_logger.filters):
            target_logger.addFilter(filt)


STATIC_DIR = Path(__file__).parent / "static"


# ---------------------------------------------------------------------------
# Request / Response Schemas (Strict extra="forbid" on sensitive bodies)
# ---------------------------------------------------------------------------

class AgentUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_\-]+$")
    name: str = Field(..., min_length=1, max_length=128)
    description: Optional[str] = Field(default=None, max_length=1000)
    system_prompt: str = Field(default="You are a helpful Nexus AI assistant.", max_length=16000)
    model_id: str = Field(..., min_length=1, max_length=128)
    credential_mode: str = Field(default="CENTRAL", pattern=r"^(CENTRAL|TENANT)$")
    voice_config: Dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    create_only: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class AgentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = Field(default=None, max_length=1000)
    system_prompt: Optional[str] = Field(default=None, max_length=16000)
    model_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    credential_mode: Optional[str] = Field(default=None, pattern=r"^(CENTRAL|TENANT)$")
    voice_config: Optional[Dict[str, Any]] = None
    enabled: Optional[bool] = None
    expected_version: Optional[int] = Field(default=None, ge=1)
    allow_disabled_update: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class AgentToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: Optional[int] = Field(default=None, ge=1)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class AgentRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="Revoked by tenant administrator", min_length=1, max_length=512)
    expected_version: Optional[int] = Field(default=None, ge=1)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class WorkerAssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    agent_id: str = Field(..., min_length=1, max_length=64)
    worker_id: Optional[str] = Field(default=None, max_length=128)
    required_capabilities: List[str] = Field(default_factory=list)
    lease_ttl_sec: float = Field(default=30.0, gt=0.0, le=300.0)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class WorkerDrainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: Optional[int] = Field(default=None, ge=1)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class VoiceSessionStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(..., min_length=1, max_length=64)
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    required_capabilities: List[str] = Field(default_factory=list)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class VoiceSessionEndRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="USER_ENDED", min_length=1, max_length=256)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class TextSessionStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(..., min_length=1, max_length=64)
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class TextMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(..., min_length=1, max_length=32768)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=128)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class AgentLibraryImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definitions: List[Dict[str, Any]] = Field(..., min_length=1, max_length=500)
    allowed_tools: List[str] = Field(default_factory=list)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class AgentLibraryActivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(..., min_length=1, max_length=128)
    credential_mode: str = Field(default="CENTRAL", pattern=r"^(CENTRAL|TENANT)$")
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class AgentDelegateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    specialist_agent_id: str = Field(..., min_length=1, max_length=128)
    task_prompt: str = Field(..., min_length=1, max_length=32768)
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    reviewer_agent_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    timeout_seconds: float = Field(default=15.0, gt=0.05, le=120.0)
    max_tokens: int = Field(default=4096, ge=1, le=200000)
    max_cost_usd: float = Field(default=0.25, gt=0.0, le=50.0)
    requires_approval: bool = False
    approved: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Optional[str] = Field(default=None, min_length=1, max_length=128)
    scenes: Optional[List[Dict[str, Any]]] = None
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    expected_version: Optional[int] = None
    tenant_id: Optional[str] = None

class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectPrepareAssetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    visual_provider_id: Optional[str] = Field(default=None, max_length=64)
    generate_voiceover: bool = False
    audio_provider_id: Optional[str] = Field(default=None, max_length=64)
    voice: str = Field(default="neutral", max_length=64)
    language: str = Field(default="en", max_length=16)
    max_cost_usd: float = Field(default=1.0, gt=0.0, le=50.0)
    approved: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Optional[str] = Field(default=None, min_length=1, max_length=128)
    scenes: Optional[List[Dict[str, Any]]] = None
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    expected_version: Optional[int] = None
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaJobSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capability: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=128)
    prompt_or_script: str = Field(..., min_length=1, max_length=16384)
    agent_id: Optional[str] = Field(default=None, max_length=64)
    params: Dict[str, Any] = Field(default_factory=dict)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=128)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0, le=50.0)
    approved: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Optional[str] = Field(default=None, min_length=1, max_length=128)
    scenes: Optional[List[Dict[str, Any]]] = None
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    expected_version: Optional[int] = None
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectPrepareAssetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    visual_provider_id: Optional[str] = Field(default=None, max_length=64)
    generate_voiceover: bool = False
    audio_provider_id: Optional[str] = Field(default=None, max_length=64)
    voice: str = Field(default="neutral", max_length=64)
    language: str = Field(default="en", max_length=16)
    max_cost_usd: float = Field(default=1.0, gt=0.0, le=50.0)
    approved: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Optional[str] = Field(default=None, min_length=1, max_length=128)
    scenes: Optional[List[Dict[str, Any]]] = None
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    expected_version: Optional[int] = None
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    workflow_type: str = Field(default="script_voiceover_visual", max_length=64)
    scene_assets: List[str] = Field(default_factory=list)
    scene_durations: List[float] = Field(default_factory=list)
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    output_filename: str = Field(default="final_render.mp4", max_length=128)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: Optional[str] = Field(default=None, max_length=64)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    approved: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Optional[str] = Field(default=None, min_length=1, max_length=128)
    scenes: Optional[List[Dict[str, Any]]] = None
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    expected_version: Optional[int] = None
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectPrepareAssetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    visual_provider_id: Optional[str] = Field(default=None, max_length=64)
    generate_voiceover: bool = False
    audio_provider_id: Optional[str] = Field(default=None, max_length=64)
    voice: str = Field(default="neutral", max_length=64)
    language: str = Field(default="en", max_length=16)
    max_cost_usd: float = Field(default=1.0, gt=0.0, le=50.0)
    approved: bool = False
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class MediaProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Optional[str] = Field(default=None, min_length=1, max_length=128)
    scenes: Optional[List[Dict[str, Any]]] = None
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    expected_version: Optional[int] = None
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class TextSessionEndRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="USER_ENDED", min_length=1, max_length=256)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class TextBatchContinueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_key: str = Field(..., min_length=1, max_length=256)
    round_idx: int = Field(default=0, ge=0, le=20)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class ModelConfigUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(..., min_length=1, max_length=128)
    credential_mode: str = Field(..., pattern=r"^(CENTRAL|TENANT)$")
    fallback_models: List[str] = Field(default_factory=list)
    enabled: bool = True
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class ToolApprovalRequest(BaseModel):
    """Forbids arbitrary caller-supplied approver_id; identity derived solely from JWT."""
    model_config = ConfigDict(extra="forbid")
    expected_tool_name: Optional[str] = None
    expected_arguments: Optional[Dict[str, Any]] = None
    reviewer_notes: Optional[str] = Field(default=None, max_length=512)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class ToolRejectCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="Action denied by reviewer", min_length=1, max_length=512)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class CredentialUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    secret_value: str = Field(..., min_length=8, max_length=4096)
    account_sid: Optional[str] = Field(default=None, max_length=128)
    api_key_secret: Optional[str] = Field(default=None, max_length=4096)
    caller_id: Optional[str] = Field(default=None, max_length=64)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class VoiceSessionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_\-]+$")
    room: Optional[str] = Field(default=None, min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_\-]+$")
    identity: Optional[str] = Field(default=None, min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_\-]+$")
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


class TokenRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    jti: str = Field(..., min_length=1, max_length=128)
    expires_at: Optional[float] = None


class DevSimulateTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    utterance: str = Field(..., max_length=4000)
    tenant_id: Optional[str] = None



class AgentMediaWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=128)
    script_text: str = Field(..., min_length=1, max_length=16384)
    visual_kind: str = Field(default="image", pattern=r"^(image|video)$")
    generate_voiceover: bool = False
    user_confirmed: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = None


# ---------------------------------------------------------------------------
# In-Memory Control-Plane Store (Used ONLY in isolated tests without Postgres)
# ---------------------------------------------------------------------------

class InMemoryControlPlaneStore:
    """Tenant-scoped in-memory metadata store for isolated FastAPI unit tests."""

    def __init__(self):
        self.agents: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.model_configs: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.agent_audit_events: List[Dict[str, Any]] = []

    def _audit(self, tenant_id: str, agent_id: str, actor_id: str, op: str, version: int, details: Dict[str, Any]) -> None:
        self.agent_audit_events.append(
            redact_agent_payload(
                {
                    "audit_id": len(self.agent_audit_events) + 1,
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "actor_id": actor_id,
                    "operation": op,
                    "version": version,
                    "details": details,
                    "created_at": time.time(),
                }
            )
        )

    def upsert_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        existing = self.agents.get((tenant_id, agent["agent_id"]))
        if existing and existing.get("revoked"):
            raise AgentConflictError(f"Agent '{agent['agent_id']}' is revoked and cannot be modified.")
        now = time.time()
        ver = int(existing["version"]) + 1 if existing else 1
        rec = redact_agent_payload(
            {
                **agent,
                "tenant_id": tenant_id,
                "enabled": bool(agent.get("enabled", True)),
                "revoked": False,
                "revoked_at": None,
                "revocation_reason": None,
                "version": ver,
                "created_at": existing["created_at"] if existing else now,
                "updated_at": now,
            }
        )
        self.agents[(tenant_id, rec["agent_id"])] = rec
        self._audit(tenant_id, rec["agent_id"], actor_id, "UPDATE" if existing else "CREATE", ver, {"enabled": rec["enabled"]})
        return rec

    def update_agent(
        self,
        tenant_id: str,
        agent_id: str,
        updates: Dict[str, Any],
        *,
        expected_version: Optional[int] = None,
        allow_disabled_update: bool = False,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        current = self.agents.get((tenant_id, agent_id))
        if not current:
            raise ModelPersistenceError(f"Agent '{agent_id}' not found for tenant '{tenant_id}'.")
        if current.get("revoked"):
            raise AgentConflictError(f"Agent '{agent_id}' is revoked and cannot be updated.")
        if not current.get("enabled", True) and not allow_disabled_update:
            raise AgentConflictError(f"Agent '{agent_id}' is disabled and cannot be updated without administrative override.")
        if expected_version is not None and int(current["version"]) != int(expected_version):
            raise AgentConflictError(f"Optimistic concurrency conflict for agent '{agent_id}'.")

        old_vc = current.get("voice_config") if isinstance(current.get("voice_config"), dict) else {}
        new_vc = updates.get("voice_config") if "voice_config" in updates and isinstance(updates["voice_config"], dict) else dict(old_vc)
        old_policies = old_vc.get("n8n_workflow_policies") or {}
        new_policies = new_vc.get("n8n_workflow_policies") or {}
        if isinstance(old_policies, dict) and isinstance(new_policies, dict):
            for wf_id, old_pol in old_policies.items():
                if not isinstance(old_pol, dict):
                    continue
                old_req = bool(old_pol.get("requires_human_approval", False)) or str(old_pol.get("risk_level", "")).lower() in ("high", "destructive_financial")
                if old_req and wf_id in new_policies and isinstance(new_policies[wf_id], dict):
                    new_pol = new_policies[wf_id]
                    new_req = bool(new_pol.get("requires_human_approval", False)) or str(new_pol.get("risk_level", "")).lower() in ("high", "destructive_financial")
                    if not new_req:
                        raise ValueError(f"Update rejected: cannot weaken mandatory approval policy for workflow '{wf_id}'.")

        new_ver = int(current["version"]) + 1
        merged = redact_agent_payload({**current, **updates, "voice_config": new_vc, "version": new_ver, "updated_at": time.time()})
        self.agents[(tenant_id, agent_id)] = merged
        self._audit(tenant_id, agent_id, actor_id, "UPDATE", new_ver, {"updated_fields": sorted(updates.keys())})
        return merged

    def set_agent_enabled(
        self, tenant_id: str, agent_id: str, *, enabled: bool, expected_version: Optional[int] = None, actor_id: str = "system"
    ) -> Dict[str, Any]:
        current = self.agents.get((tenant_id, agent_id))
        if not current:
            raise ModelPersistenceError(f"Agent '{agent_id}' not found for tenant '{tenant_id}'.")
        if current.get("revoked"):
            raise AgentConflictError(f"Agent '{agent_id}' is permanently revoked.")
        if expected_version is not None and int(current["version"]) != int(expected_version):
            raise AgentConflictError(f"Optimistic concurrency conflict for agent '{agent_id}'.")
        new_ver = int(current["version"]) + 1
        updated = {**current, "enabled": bool(enabled), "version": new_ver, "updated_at": time.time()}
        self.agents[(tenant_id, agent_id)] = updated
        self._audit(tenant_id, agent_id, actor_id, "ENABLE" if enabled else "DISABLE", new_ver, {"enabled": bool(enabled)})
        return updated

    def revoke_agent(
        self, tenant_id: str, agent_id: str, *, reason: str = "Revoked", expected_version: Optional[int] = None, actor_id: str = "system"
    ) -> Dict[str, Any]:
        current = self.agents.get((tenant_id, agent_id))
        if not current:
            raise ModelPersistenceError(f"Agent '{agent_id}' not found for tenant '{tenant_id}'.")
        if expected_version is not None and int(current["version"]) != int(expected_version):
            raise AgentConflictError(f"Optimistic concurrency conflict for agent '{agent_id}'.")
        now = time.time()
        new_ver = int(current["version"]) + 1
        updated = {
            **current,
            "enabled": False,
            "revoked": True,
            "revoked_at": current.get("revoked_at") or now,
            "revocation_reason": reason,
            "version": new_ver,
            "updated_at": now,
        }
        self.agents[(tenant_id, agent_id)] = updated
        self._audit(tenant_id, agent_id, actor_id, "REVOKE", new_ver, {"reason": reason})
        return updated

    def get_agent_runtime_status(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        current = self.agents.get((tenant_id, agent_id))
        if not current:
            return None
        return {
            "tenant_id": tenant_id,
            "agent_id": agent_id,
            "enabled": bool(current.get("enabled", True)),
            "revoked": bool(current.get("revoked", False)),
            "revoked_at": current.get("revoked_at"),
            "revocation_reason": current.get("revocation_reason"),
            "version": int(current.get("version", 1)),
            "updated_at": float(current.get("updated_at", 0.0)),
            "session_counts": {},
        }

    def list_agent_audit_events(self, tenant_id: str, agent_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        res = [e for e in self.agent_audit_events if e["tenant_id"] == tenant_id and (agent_id is None or e["agent_id"] == agent_id)]
        return list(reversed(res))[:limit]

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        rec = self.agents.get((tenant_id, agent_id))
        return redact_agent_payload(rec) if rec is not None else None

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [redact_agent_payload(v) for (t, _), v in self.agents.items() if t == tenant_id]

    def upsert_model_config(self, tenant_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        rec = {**cfg, "tenant_id": tenant_id, "updated_at": time.time()}
        self.model_configs[(tenant_id, rec["model_id"])] = rec
        return rec

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [v for (t, _), v in self.model_configs.items() if t == tenant_id]


# ---------------------------------------------------------------------------
# Control-Plane Service Container
# ---------------------------------------------------------------------------

_INVALID_BOOL = object()


def _parse_strict_bool_flag(raw: Optional[str]) -> Any:
    if raw is None or not raw.strip():
        return None
    norm = raw.strip().lower()
    if norm == "true":
        return True
    if norm == "false":
        return False
    return _INVALID_BOOL


def resolve_legacy_worker_ws_policy(
    *,
    strict_mode: bool,
    require_carrier_edge: Optional[bool] = None,
    enable_legacy_worker_ws: Optional[bool] = None,
) -> Tuple[bool, bool, str]:
    """
    Fail-closed policy resolver for legacy direct worker WebSocket routes (`/ws/streams/...`).

    Returns `(legacy_enabled, effective_require_carrier_edge, reason)`:
    - Default: `legacy_enabled = False` (safe/disabled).
    - Strict mode or CarrierMediaEdge enforcement: ALWAYS `legacy_enabled = False`.
    - Invalid, unrecognized, or contradictory env/args NEVER enable legacy access.
    - Development compat is possible ONLY via explicit opt-in when strict mode and edge enforcement are off.
    """
    env_edge_raw = _parse_strict_bool_flag(os.environ.get("NEXUS_REQUIRE_CARRIER_EDGE"))
    if env_edge_raw is _INVALID_BOOL:
        return False, True, "INVALID_CARRIER_EDGE_SETTING_FAIL_CLOSED"

    if require_carrier_edge is not None and not isinstance(require_carrier_edge, bool):
        return False, True, "INVALID_CARRIER_EDGE_ARG_FAIL_CLOSED"

    if strict_mode:
        return False, True, "STRICT_MODE_DISABLES_LEGACY_WS"

    eff_edge = True if (require_carrier_edge is True or env_edge_raw is True) else False
    if eff_edge:
        return False, True, "CARRIER_EDGE_ENFORCED"

    env_leg_raw = _parse_strict_bool_flag(os.environ.get("NEXUS_ENABLE_LEGACY_WORKER_WS"))
    if env_leg_raw is _INVALID_BOOL:
        return False, eff_edge, "INVALID_LEGACY_WS_SETTING_FAIL_CLOSED"

    if enable_legacy_worker_ws is not None and not isinstance(enable_legacy_worker_ws, bool):
        return False, eff_edge, "INVALID_LEGACY_WS_ARG_FAIL_CLOSED"

    # Contradictory settings fail closed
    if enable_legacy_worker_ws is True and env_leg_raw is False:
        return False, eff_edge, "CONTRADICTORY_LEGACY_WS_SETTING_FAIL_CLOSED"
    if enable_legacy_worker_ws is False:
        return False, eff_edge, "EXPLICITLY_DISABLED"

    if enable_legacy_worker_ws is True:
        return True, eff_edge, "EXPLICIT_DEV_COMPAT_OPT_IN"

    env_name = (os.environ.get("NEXUS_ENV") or "").strip().lower()
    if env_leg_raw is True and env_name == "development":
        return True, eff_edge, "ENV_DEV_COMPAT_OPT_IN"

    return False, eff_edge, "SAFE_DEFAULT_DISABLED"


class ControlPlaneDependencies:
    def __init__(
        self,
        authenticator: Optional[Any] = None,
        model_repo: Optional[Any] = None,
        telephony_repo: Optional[Any] = None,
        kms_provider: Optional[Any] = None,
        revocation_store: Optional[JTIRevocationStore] = None,
        control_store: Optional[Any] = None,
        trusted_proxies: Optional[TrustedProxyConfig] = None,
        metrics_auth_token: Optional[str] = None,
        carrier_route_resolver: Optional[Callable[[str, str, Dict[str, Any]], Optional[Dict[str, Any]]]] = None,
        model_manager: Optional[Any] = None,
        stream_token_secret: Optional[str] = None,
        strict_mode: Optional[bool] = None,
        livekit_health_checker: Optional[Callable[[], bool]] = None,
        stt_factory: Optional[Callable[[], Any]] = None,
        tts_factory: Optional[Callable[[], Any]] = None,
        sfu_eviction_coordinator: Optional[Any] = None,
        livekit_room_admin: Optional[Any] = None,
        require_takeover_eviction: Optional[bool] = None,
        require_carrier_edge: Optional[bool] = None,
        enable_legacy_worker_ws: Optional[bool] = None,
        carrier_edge_public_url: Optional[str] = None,
        carrier_edge_auth_secret: Optional[str] = None,
        carrier_edge_node_id: Optional[str] = None,
        carrier_capability_ttl_sec: float = 30.0,
        carrier_edge: Optional[Any] = None,
        session_dispatcher: Optional[Callable[[Dict[str, Any]], Any]] = None,
        session_terminator: Optional[Callable[[str, str], Any]] = None,
        require_livekit_dispatch: Optional[bool] = None,
        mcp_bridge: Optional[Any] = None,
        n8n_bridge: Optional[Any] = None,
    ):
        env_strict = is_strict_environment()
        if strict_mode is False and env_strict:
            raise ConfigurationError(
                "Cannot downgrade strict_mode=False when NEXUS_ENV requires strict mode (staging/production)."
            )
        self.strict_mode = env_strict or bool(strict_mode)
        self.authenticator = authenticator
        self.session_dispatcher = session_dispatcher
        self.session_terminator = session_terminator
        self.require_livekit_dispatch = env_strict if require_livekit_dispatch is None else bool(require_livekit_dispatch)
        self.model_repo = model_repo
        self.telephony_repo = telephony_repo
        self.kms_provider = kms_provider
        self.revocation_store = revocation_store
        if control_store is not None:
            self.control_store = control_store
        elif self.strict_mode:
            self.control_store = None
        else:
            self.control_store = InMemoryControlPlaneStore()
        self.trusted_proxies = trusted_proxies or self._load_trusted_proxies()
        self.metrics_auth_token = (
            metrics_auth_token
            if metrics_auth_token is not None
            else (os.environ.get("NEXUS_METRICS_AUTH_TOKEN") or "").strip() or None
        )
        self.carrier_route_resolver = carrier_route_resolver
        self.model_manager = model_manager
        self.mcp_bridge = mcp_bridge
        self.n8n_bridge = n8n_bridge
        raw_stream_secret = (stream_token_secret or os.environ.get("NEXUS_STREAM_TOKEN_SECRET") or "").strip()
        if raw_stream_secret:
            self.stream_token_secret = raw_stream_secret
        elif self.strict_mode:
            self.stream_token_secret = ""
        else:
            self.stream_token_secret = secrets.token_hex(32)
        self.livekit_health_checker = livekit_health_checker
        self.stt_factory: Optional[Callable[[], Any]] = stt_factory
        self.tts_factory: Optional[Callable[[], Any]] = tts_factory
        self.sfu_eviction_coordinator = sfu_eviction_coordinator
        self.livekit_room_admin = livekit_room_admin
        self.require_takeover_eviction = require_takeover_eviction
        (
            self.legacy_worker_ws_enabled,
            self.require_carrier_edge,
            self.legacy_worker_ws_policy_reason,
        ) = resolve_legacy_worker_ws_policy(
            strict_mode=self.strict_mode,
            require_carrier_edge=require_carrier_edge,
            enable_legacy_worker_ws=enable_legacy_worker_ws,
        )
        self.carrier_edge = carrier_edge
        raw_edge_url = (
            carrier_edge_public_url
            if carrier_edge_public_url is not None
            else (os.environ.get("NEXUS_CARRIER_EDGE_PUBLIC_URL") or "")
        ).strip()
        if raw_edge_url:
            if raw_edge_url.startswith("https://"):
                raw_edge_url = "wss://" + raw_edge_url[len("https://") :]
            elif raw_edge_url.startswith("http://") and not self.strict_mode:
                raw_edge_url = "ws://" + raw_edge_url[len("http://") :]
            parsed_edge = urlparse(raw_edge_url)
            if parsed_edge.scheme not in ("ws", "wss") or not parsed_edge.netloc or parsed_edge.query or parsed_edge.fragment or "@" in parsed_edge.netloc:
                raise ConfigurationError("Invalid carrier_edge_public_url configuration.")
            if self.strict_mode and (parsed_edge.scheme != "wss" or ".internal" in parsed_edge.netloc.lower()):
                raise ConfigurationError("Strict mode requires public wss:// carrier_edge_public_url (not ws:// or .internal).")
            self.carrier_edge_public_url: Optional[str] = raw_edge_url.rstrip("/")
        else:
            self.carrier_edge_public_url = None

        raw_edge_secret = (
            (carrier_edge_auth_secret or "").strip()
            or (str(getattr(carrier_edge, "edge_auth_secret", "") or "").strip() if carrier_edge is not None else "")
            or (os.environ.get("NEXUS_CARRIER_EDGE_AUTH_SECRET") or "").strip()
        )
        if not raw_edge_secret:
            if len(self.stream_token_secret) >= 16:
                raw_edge_secret = self.stream_token_secret
            elif not self.strict_mode:
                raw_edge_secret = secrets.token_hex(32)
        self.carrier_edge_auth_secret = raw_edge_secret
        self.carrier_edge_node_id = (
            (carrier_edge_node_id or "").strip()
            or (str(getattr(carrier_edge, "edge_node_id", "") or "").strip() if carrier_edge is not None else "")
            or (os.environ.get("NEXUS_CARRIER_EDGE_NODE_ID") or "").strip()
            or "carrier-edge-1"
        )
        ttl_val = float(carrier_capability_ttl_sec)
        if ttl_val <= 0 or ttl_val > 120:
            raise ConfigurationError("carrier_capability_ttl_sec must be within (0, 120].")
        self.carrier_capability_ttl_sec = ttl_val

    @staticmethod
    def _load_trusted_proxies() -> TrustedProxyConfig:
        raw = os.environ.get("NEXUS_TRUSTED_PROXY_IPS", "127.0.0.1/32")
        entries = tuple(part.strip() for part in raw.split(",") if part.strip())
        return TrustedProxyConfig(trusted_cidrs=entries)

    def get_authenticator(self) -> Any:
        if self.authenticator is not None:
            return self.authenticator
        oidc = build_oidc_authenticator_from_env(revocation_store=self.revocation_store)
        if oidc is not None:
            self.authenticator = oidc
            return self.authenticator
        if self.strict_mode:
            raise AuthenticationBoundaryNotConfiguredError(
                "OIDC/JWKS RS256 authentication is required in staging/production; HS256 fallback is prohibited."
            )
        hs = PrincipalAuthenticator.from_env_optional(revocation_store=self.revocation_store)
        if hs is not None:
            self.authenticator = hs
        return self.authenticator


def bootstrap_control_plane_dependencies(
    *,
    strict_mode: Optional[bool] = None,
    kms_provider: Optional[Any] = None,
    revocation_store: Optional[JTIRevocationStore] = None,
    authenticator: Optional[Any] = None,
    model_repo: Optional[Any] = None,
    telephony_repo: Optional[Any] = None,
    model_manager: Optional[Any] = None,
    livekit_health_checker: Optional[Callable[[], bool]] = None,
    stt_factory: Optional[Callable[[], Any]] = None,
    tts_factory: Optional[Callable[[], Any]] = None,
    bootstrap_keks_from_db: Optional[bool] = None,
    verify_health: bool = True,
    mcp_bridge: Optional[Any] = None,
    n8n_bridge: Optional[Any] = None,
) -> ControlPlaneDependencies:
    """
    Explicit fail-closed production/runtime dependency bootstrap (Phase 3B.2.1/3B.2.2).
    Constructs and verifies PostgreSQL model & telephony repositories, KMS provider,
    durable Redis JTI revocation store, OIDC authenticator, ModelManager with OpenRouterAdapter,
    configured STT/TTS speech factories (never mock in strict mode), and shared stream token secret.
    """
    from src.core.model_manager import ExecutionMode, ModelManager, ProviderType
    from src.core.model_persistence import PostgresModelRepository
    from src.core.pricing_catalogue import PricingCatalogue
    from src.telephony.persistence import PostgresTelephonyRepository

    cfg = load_and_validate_runtime_config(role="control_plane")
    if strict_mode is False and cfg.strict_mode:
        raise ConfigurationError(
            "Cannot downgrade strict_mode=False when NEXUS_ENV requires strict mode (staging/production)."
        )
    strict = cfg.strict_mode or bool(strict_mode)

    kms = kms_provider or build_kms_provider_from_env(strict_mode=strict)
    if verify_health and not kms.health_check():
        raise KMSUnavailableError("Configured KMS provider failed startup health_check (failing closed).")

    rev_store = revocation_store
    if rev_store is None:
        if not cfg.redis_url:
            raise AuthenticationInfrastructureError(
                "NEXUS_REDIS_URL is required to initialize RedisJTIRevocationStore (no in-memory fallback)."
            )
        rev_store = RedisJTIRevocationStore(redis_url=cfg.redis_url)
    if verify_health and not rev_store.health_check():
        raise AuthenticationInfrastructureError("Redis JTI revocation store failed startup health_check.")

    auth = authenticator or build_oidc_authenticator_from_env(revocation_store=rev_store)
    if auth is None and not strict:
        auth = PrincipalAuthenticator.from_env_optional(revocation_store=rev_store)
    if auth is None:
        raise AuthenticationBoundaryNotConfiguredError(
            "Control-plane authentication boundary not configured (OIDC/JWKS required in staging/prod)."
        )
    if strict and not isinstance(auth, OIDCPrincipalAuthenticator):
        raise AuthenticationBoundaryNotConfiguredError(
            "Staging/production requires OIDCPrincipalAuthenticator (RS256 JWKS); HS256 fallback is prohibited."
        )

    m_repo = model_repo
    if m_repo is None:
        resolved_bootstrap_keks = strict if bootstrap_keks_from_db is None else bool(bootstrap_keks_from_db)
        m_repo = PostgresModelRepository(
            pg_uri=cfg.db_runtime_url,
            maintenance_pg_uri=cfg.db_maintenance_url,
            kms_provider=kms if (strict or resolved_bootstrap_keks) else None,
            authenticator=auth,
            bootstrap_keks_from_db=resolved_bootstrap_keks,
        )
    if verify_health and (not hasattr(m_repo, "health_check") or not m_repo.health_check()):
        raise RuntimeError("PostgresModelRepository failed startup connectivity check.")

    t_repo = telephony_repo
    if t_repo is None:
        shared_crypto = getattr(m_repo, "crypto", None)
        t_repo = PostgresTelephonyRepository(
            conninfo=cfg.db_runtime_url,
            maintenance_conninfo=cfg.db_maintenance_url,
            crypto_engine=shared_crypto,
            kms_provider=None if shared_crypto is not None else kms,
        )
    if verify_health and (not hasattr(t_repo, "health_check") or not t_repo.health_check()):
        raise RuntimeError("PostgresTelephonyRepository failed startup connectivity check.")
    VoiceSecurityValidator.set_durable_telephony_repo(t_repo)

    mm = model_manager
    if mm is None:
        from src.core.config_schema import build_openrouter_budget_dependencies

        budget_policy, guardrail_ctrl, settlement_ledger = build_openrouter_budget_dependencies(cfg)
        mm = ModelManager(
            persistence=m_repo,
            pricing_catalogue=PricingCatalogue(),
            execution_mode=ExecutionMode(cfg.model_execution_mode),
            require_persistence=strict,
            allow_direct_provider_fallback=cfg.allow_direct_provider_fallback,
            register_default_openrouter=True,
            openrouter_base_url=cfg.openrouter_base_url,
            budget_policy=budget_policy,
            guardrail_controller=guardrail_ctrl,
            settlement_ledger=settlement_ledger,
            require_budget_enforcement=True,
        )
    if ProviderType.OPENROUTER not in mm.adapters:
        raise RuntimeError("ModelManager failed startup check: OpenRouterAdapter not registered.")
    if strict and mm.execution_mode != ExecutionMode.LIVE_ONLY:
        raise RuntimeError("ModelManager must run in ExecutionMode.LIVE_ONLY in staging/production.")

    stream_secret = cfg.stream_token_secret or ""
    if strict and len(stream_secret) < 32:
        raise ConfigurationError("NEXUS_STREAM_TOKEN_SECRET (>= 32 chars) is required in staging/production.")

    default_stt_factory, default_tts_factory = make_speech_factories(cfg)
    resolved_stt_factory = stt_factory or default_stt_factory
    resolved_tts_factory = tts_factory or default_tts_factory
    if strict:
        sample_stt = resolved_stt_factory()
        sample_tts = resolved_tts_factory()
        if isinstance(sample_stt, MockSTT) or isinstance(sample_tts, MockTTS):
            raise ConfigurationError("MockSTT/MockTTS factories are prohibited in staging/production control plane.")

    lk_coord = None
    lk_dispatcher = None
    lk_terminator = None
    lk_url_cfg = (getattr(cfg, "livekit_url", None) or os.environ.get("LIVEKIT_URL", "")).strip()
    lk_key_cfg = (getattr(cfg, "livekit_api_key", None) or os.environ.get("LIVEKIT_API_KEY", "")).strip()
    lk_sec_cfg = (getattr(cfg, "livekit_api_secret", None) or os.environ.get("LIVEKIT_API_SECRET", "")).strip()
    if strict and (not lk_url_cfg or not lk_key_cfg or not lk_sec_cfg):
        raise ConfigurationError(
            "LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET are required in staging/production."
        )
    if lk_url_cfg and lk_key_cfg and lk_sec_cfg:
        from src.core.livekit_dispatch import LiveKitSessionDispatcher, LiveKitSessionTerminator
        lk_coord = SfuEvictionCoordinator.from_env(
            repo=t_repo,
            livekit_url=lk_url_cfg,
            api_key=lk_key_cfg,
            api_secret=lk_sec_cfg,
        )
        lk_dispatcher = LiveKitSessionDispatcher(
            livekit_url=lk_url_cfg,
            api_key=lk_key_cfg,
            api_secret=lk_sec_cfg,
            model_repo=m_repo,
            agent_name=cfg.livekit_agent_name,
        )
        lk_terminator = LiveKitSessionTerminator(
            livekit_url=lk_url_cfg,
            api_key=lk_key_cfg,
            api_secret=lk_sec_cfg,
            model_repo=m_repo,
            room_prefix_fn=_tenant_room_prefix,
        )

    return ControlPlaneDependencies(
        authenticator=auth,
        model_repo=m_repo,
        telephony_repo=t_repo,
        kms_provider=kms,
        revocation_store=rev_store,
        control_store=m_repo,
        trusted_proxies=TrustedProxyConfig(trusted_cidrs=cfg.trusted_proxy_ips),
        metrics_auth_token=cfg.metrics_auth_token,
        model_manager=mm,
        stream_token_secret=stream_secret or None,
        strict_mode=strict,
        livekit_health_checker=livekit_health_checker,
        stt_factory=resolved_stt_factory,
        tts_factory=resolved_tts_factory,
        sfu_eviction_coordinator=lk_coord,
        session_dispatcher=lk_dispatcher,
        session_terminator=lk_terminator,
        require_livekit_dispatch=strict,
        carrier_edge_public_url=os.environ.get("NEXUS_CARRIER_EDGE_PUBLIC_URL"),
        carrier_edge_auth_secret=os.environ.get("NEXUS_CARRIER_EDGE_AUTH_SECRET"),
        carrier_edge_node_id=os.environ.get("NEXUS_CARRIER_EDGE_NODE_ID"),
        mcp_bridge=mcp_bridge,
        n8n_bridge=n8n_bridge,
    )


def probe_livekit_sfu(
    livekit_url: str,
    api_key: str,
    api_secret: str,
    timeout_sec: float = 2.0,
) -> bool:
    """
    Bounded active readiness probe against LiveKit Server Twirp RoomService (`ListRooms`).
    Verifies both network reachability and API key/secret validity; fails closed on any error.
    """
    clean_url = (livekit_url or "").strip()
    clean_key = (api_key or "").strip()
    clean_secret = (api_secret or "").strip()
    if not clean_url or not clean_key or not clean_secret:
        return False
    if clean_url.startswith("wss://"):
        http_base = "https://" + clean_url[len("wss://"):]
    elif clean_url.startswith("ws://"):
        http_base = "http://" + clean_url[len("ws://"):]
    elif clean_url.startswith(("http://", "https://")):
        http_base = clean_url
    else:
        return False
    http_base = http_base.rstrip("/")
    try:
        tok = (
            api.AccessToken(api_key=clean_key, api_secret=clean_secret)
            .with_identity("nexus-readiness-probe")
            .with_ttl(timedelta(seconds=30))
            .with_grants(api.VideoGrants(room_list=True))
            .to_jwt()
        )
        with httpx.Client(timeout=timeout_sec, follow_redirects=False) as client:
            resp = client.post(
                f"{http_base}/twirp/livekit.RoomService/ListRooms",
                json={},
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                },
            )
            return resp.status_code == 200
    except Exception:
        return False


def _tenant_room_prefix(tenant_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_\-]", "-", tenant_id.strip())[:24]
    return f"nexus-voice-{slug}-"


def _issue_scoped_livekit_token(
    principal: AuthenticatedPrincipal,
    room: str,
    identity: str,
    *,
    ttl_seconds: int = 300,
    allow_verified_isolated_room: bool = False,
) -> Dict[str, Any]:
    api_key = os.environ.get("LIVEKIT_API_KEY", "").strip()
    api_secret = os.environ.get("LIVEKIT_API_SECRET", "").strip()
    livekit_url = os.environ.get("LIVEKIT_URL", "").strip()
    if not api_key or not api_secret or not livekit_url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error_code": "ERR_LIVEKIT_UNCONFIGURED",
                "message": "LiveKit credentials not configured: LIVEKIT_API_KEY, LIVEKIT_API_SECRET, and LIVEKIT_URL must all be set.",
            },
        )

    required_prefix = _tenant_room_prefix(principal.tenant_id)
    if not room.startswith(required_prefix) and not (allow_verified_isolated_room and room.startswith("nxrm-")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ERR_ROOM_TENANT_FORBIDDEN",
                "message": f"Unauthorized room name: rooms must start with tenant-scoped prefix '{required_prefix}'.",
            },
        )

    bounded_ttl = max(30, min(300, int(ttl_seconds)))
    token = (
        api.AccessToken(api_key=api_key, api_secret=api_secret)
        .with_identity(identity)
        .with_name(f"Principal ({principal.principal_id[:16]})")
        .with_ttl(timedelta(seconds=bounded_ttl))
        .with_grants(
            api.VideoGrants(
                room_create=False,
                room_list=False,
                room_admin=False,
                room_record=False,
                ingress_admin=False,
                hidden=False,
                recorder=False,
                room_join=True,
                room=room,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
                can_update_own_metadata=False,
            )
        )
    )
    return {
        "status": "success",
        "token": token.to_jwt(),
        "url": livekit_url,
        "room": room,
        "identity": identity,
        "tenant_id": principal.tenant_id,
        "expires_in_seconds": bounded_ttl,
    }


def _sign_stream_token(
    secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    ttl_sec: int = 900,
    nonce: Optional[str] = None,
) -> str:
    exp = int(time.time()) + ttl_sec
    tok_nonce = nonce or secrets.token_hex(16)
    payload = f"{tenant_id}|{carrier}|{call_sid}|{exp}|{tok_nonce}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{tenant_id}.{carrier}.{exp}.{tok_nonce}.{sig}"


def _verify_stream_token(
    secret: str, token: Optional[str], carrier: str, call_sid: str
) -> Optional[Tuple[str, str, int]]:
    if not token or not secret:
        return None
    parts = token.split(".")
    if len(parts) != 5:
        return None
    tenant_id, tok_carrier, exp_raw, nonce, provided_sig = parts
    if tok_carrier != carrier or not tenant_id or not nonce:
        return None
    try:
        exp = int(exp_raw)
    except ValueError:
        return None
    if time.time() > exp:
        return None
    payload = f"{tenant_id}|{carrier}|{call_sid}|{exp}|{nonce}"
    expected_sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        return None
    return tenant_id, nonce, exp


async def _parse_carrier_payload(request: Request) -> Dict[str, Any]:
    raw_bytes = await request.body()
    if not raw_bytes:
        return {}
    content_type = (request.headers.get("content-type") or "").lower()
    text = raw_bytes.decode("utf-8", errors="replace")
    if "application/json" in content_type or text.lstrip().startswith("{"):
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    form = parse_qs(text, keep_blank_values=True)
    return {k: (v[0] if len(v) == 1 else v) for k, v in form.items()}


def _resolve_carrier_route(ctx: ControlPlaneDependencies, carrier: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    destination = str(
        payload.get("To")
        or payload.get("DialWhomNumber")
        or payload.get("AccountSid")
        or ""
    ).strip()
    route = None
    if ctx.carrier_route_resolver is not None:
        route = ctx.carrier_route_resolver(carrier, destination, payload)
    elif ctx.telephony_repo is not None and hasattr(ctx.telephony_repo, "resolve_carrier_route"):
        route = ctx.telephony_repo.resolve_carrier_route(carrier, destination, payload)
    if not route or not route.get("tenant_id"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ERR_CARRIER_ROUTE_UNRESOLVED",
                "message": f"Server could not resolve tenant credentials for {carrier} webhook.",
            },
        )
    return route


def _map_persistence_exception(exc: Exception) -> HTTPException:
    msg = str(exc)
    name = type(exc).__name__
    if isinstance(exc, AuthenticationError):
        return map_auth_exception_to_http(exc)
    if name in ("ApprovalReplayError", "ConcurrentToolExecutionError", "AmbiguousToolExecutionError"):
        return HTTPException(status_code=409, detail={"error_code": name, "message": msg})
    if name in ("ApprovalExpiredError",):
        return HTTPException(status_code=410, detail={"error_code": name, "message": msg})
    if name in ("ConflictingToolExecutionError", "InvalidStateTransitionError"):
        code = "ERR_TOOL_ARGUMENTS_UNRECOVERABLE" if "ERR_TOOL_ARGUMENTS_UNRECOVERABLE" in msg else name
        return HTTPException(status_code=409, detail={"error_code": code, "message": msg})
    if name in ("InvalidKeyError", "TamperedCredentialError", "LegacyCiphertextRejectedError"):
        return HTTPException(
            status_code=409,
            detail={"error_code": "ERR_TOOL_CRYPTO_FAILED", "message": "Tool execution cryptographic verification failed."},
        )
    if "does not exist" in msg.lower():
        return HTTPException(status_code=404, detail={"error_code": "ERR_NOT_FOUND", "message": msg})
    return HTTPException(status_code=400, detail={"error_code": name, "message": msg})


def create_control_plane_app(
    deps: Optional[ControlPlaneDependencies] = None,
    enable_dev_simulation: Optional[bool] = None,
    mount_static_ui: bool = True,
    strict_startup: Optional[bool] = None,
) -> FastAPI:
    """
    Builds the authenticated FastAPI Control-Plane ASGI application (DEC-001).
    In staging/production (or when `strict_startup=True`), missing `deps` triggers
    `bootstrap_control_plane_dependencies()` and fails closed on any missing or unhealthy dependency.
    """
    env_strict = is_strict_environment()
    if strict_startup is False and env_strict:
        raise ConfigurationError(
            "Cannot downgrade strict_startup=False when NEXUS_ENV requires strict mode (staging/production)."
        )
    strict_flag = env_strict or bool(strict_startup)
    if deps is not None:
        if strict_flag and not deps.strict_mode:
            raise ConfigurationError(
                "Cannot attach non-strict ControlPlaneDependencies in a strict environment (staging/production)."
            )
        ctx = deps
    elif strict_flag:
        ctx = bootstrap_control_plane_dependencies(strict_mode=True)
    else:
        ctx = ControlPlaneDependencies(strict_mode=False)

    install_log_redaction_filters()

    app = FastAPI(
        title="Nexus Agent Platform — Control Plane API",
        version="3B.2",
        docs_url=None if os.environ.get("NEXUS_ENV", "").lower() in ("production", "staging") else "/docs",
        redoc_url=None,
    )
    app.state.deps = ctx
    app.state.agent_library = AgentLibraryCatalog(model_repo=ctx.model_repo)
    app.state.agent_memory = AgentMemoryStore(model_repo=ctx.model_repo)
    app.state.agent_scheduler = AgentTaskScheduler(model_repo=ctx.model_repo)
    app.state.media_provider_router = MediaProviderRouter(model_manager=ctx.model_manager, model_repo=ctx.model_repo)
    app.state.media_coordinator = IsolatedMediaCoordinator(
        model_repo=ctx.model_repo,
        provider_router=app.state.media_provider_router,
    )
    from src.core.conversational_execution import ConversationalExecutionEngine
    from src.core.mem0_adapter import Mem0Adapter
    from src.tools.agent_reach_adapter import AgentReachAdapter

    app.state.agent_reach = AgentReachAdapter()
    app.state.mem0 = Mem0Adapter(memory_store=app.state.agent_memory)
    app.state.conversational_engine = ConversationalExecutionEngine(
        model_repo=ctx.model_repo,
        model_manager=ctx.model_manager,
        mcp_bridge=ctx.mcp_bridge,
        media_coordinator=app.state.media_coordinator,
        memory_store=app.state.agent_memory,
        n8n_bridge=ctx.n8n_bridge,
        mem0_adapter=app.state.mem0,
        strict_mode=ctx.strict_mode,
    )

    auth_any = make_principal_dependency(ctx.get_authenticator)
    auth_edge_token_mint = make_principal_dependency(ctx.get_authenticator, required_permission="edge:token:mint")
    auth_voice = make_principal_dependency(ctx.get_authenticator, required_permission="voice:session:create")
    auth_agent_read = make_principal_dependency(ctx.get_authenticator, required_permission="agent:read")
    auth_agent_write = make_principal_dependency(ctx.get_authenticator, required_permission="agent:write")
    auth_model_read = make_principal_dependency(ctx.get_authenticator, required_permission="model:read")
    auth_model_write = make_principal_dependency(ctx.get_authenticator, required_permission="model:write")
    auth_tool_read = make_principal_dependency(ctx.get_authenticator, required_permission="tool:read")
    auth_tool_execute = make_principal_dependency(ctx.get_authenticator, required_permission="tool:execute")
    auth_tool_approve = make_principal_dependency(ctx.get_authenticator, required_permission="tool:approve")
    auth_tool_reject = make_principal_dependency(
        ctx.get_authenticator, required_any_permission=("tool:approve", "tool:reject")
    )
    auth_cred_read = make_principal_dependency(ctx.get_authenticator, required_permission="credentials:read")
    auth_cred_write = make_principal_dependency(ctx.get_authenticator, required_permission="credentials:write")
    auth_voice_read = make_principal_dependency(ctx.get_authenticator, required_permission="voice:read")
    auth_usage_read = make_principal_dependency(ctx.get_authenticator, required_permission="usage:read")
    auth_admin_maint = make_principal_dependency(ctx.get_authenticator, required_permission="admin:maintenance")
    auth_revoke = make_principal_dependency(ctx.get_authenticator, required_permission="auth:revoke")

    # ------------------------------------------------------------------
    # Liveness & Readiness
    # ------------------------------------------------------------------

    @app.get("/api/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "healthy",
            "service": "nexus-control-plane",
            "architecture": "fastapi-asgi",
            "metrics_port": int(os.environ.get("NEXUS_METRICS_PORT", "9090")),
        }

    @app.get("/api/readiness")
    def readiness() -> Response:
        from src.core.model_manager import ExecutionMode, ProviderType

        model_db_ready = bool(
            ctx.model_repo is not None
            and hasattr(ctx.model_repo, "health_check")
            and ctx.model_repo.health_check()
        )
        telephony_db_ready = bool(
            ctx.telephony_repo is not None
            and hasattr(ctx.telephony_repo, "health_check")
            and ctx.telephony_repo.health_check()
        )
        revocation_ready = bool(
            ctx.revocation_store is not None
            and ctx.revocation_store.health_check()
        )
        kms_ready = bool(
            ctx.kms_provider is not None
            and hasattr(ctx.kms_provider, "health_check")
            and ctx.kms_provider.health_check()
        )
        try:
            resolved_auth = ctx.get_authenticator()
        except Exception:
            resolved_auth = None
        auth_ready = bool(
            resolved_auth is not None
            and (not ctx.strict_mode or isinstance(resolved_auth, OIDCPrincipalAuthenticator))
        )
        mm_ready = bool(
            ctx.model_manager is not None
            and ProviderType.OPENROUTER in getattr(ctx.model_manager, "adapters", {})
            and (not ctx.strict_mode or getattr(ctx.model_manager, "persistence", None) is not None)
            and (not ctx.strict_mode or getattr(ctx.model_manager, "execution_mode", None) == ExecutionMode.LIVE_ONLY)
        )
        if ctx.livekit_health_checker is not None:
            lk_ready = bool(ctx.livekit_health_checker())
        else:
            lk_ready = probe_livekit_sfu(
                livekit_url=os.environ.get("LIVEKIT_URL", ""),
                api_key=os.environ.get("LIVEKIT_API_KEY", ""),
                api_secret=os.environ.get("LIVEKIT_API_SECRET", ""),
            )
        speech_engines_ready = (
            (ctx.stt_factory is not None and ctx.tts_factory is not None)
            if ctx.strict_mode
            else True
        )
        stream_secret_ready = bool(ctx.stream_token_secret) and (
            not ctx.strict_mode or len(ctx.stream_token_secret) >= 32
        )

        ready = (
            model_db_ready
            and telephony_db_ready
            and revocation_ready
            and kms_ready
            and auth_ready
            and mm_ready
            and lk_ready
            and speech_engines_ready
            and stream_secret_ready
        )
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "unready",
                "model_repo_ready": model_db_ready,
                "telephony_repo_ready": telephony_db_ready,
                "revocation_store_ready": revocation_ready,
                "kms_ready": kms_ready,
                "authenticator_ready": auth_ready,
                "model_manager_ready": mm_ready,
                "livekit_ready": lk_ready,
                "speech_engines_ready": speech_engines_ready,
                "stream_secret_ready": stream_secret_ready,
            },
        )

    # ------------------------------------------------------------------
    # Identity / Trusted Proxy Diagnostic
    # ------------------------------------------------------------------

    @app.get("/api/v1/runtime/whoami")
    def whoami(request: Request, auth=Depends(auth_any)) -> Dict[str, Any]:
        principal, _ = auth
        return {
            "principal_id": principal.principal_id,
            "tenant_id": principal.tenant_id,
            "roles": list(principal.roles),
            "permissions": list(principal.permissions),
            "auth_method": principal.auth_method,
            "peer_ip": extract_client_ip(request),
            "external_url": reconstruct_external_url(request, ctx.trusted_proxies),
        }

    # ------------------------------------------------------------------
    # Voice Session Token Issuance (Tenant-Bound)
    # ------------------------------------------------------------------

    @app.get("/api/token")
    def get_livekit_token(
        room: Optional[str] = Query(default=None),
        identity: Optional[str] = Query(default=None),
        session_id: Optional[str] = Query(default=None),
        call_sid: Optional[str] = Query(default=None),
        carrier: Optional[str] = Query(default=None),
        owner_id: Optional[str] = Query(default=None),
        fencing_generation: Optional[int] = Query(default=None),
        auth=Depends(auth_voice),
    ) -> Dict[str, Any]:
        principal, _ = auth
        if session_id is not None:
            clean_sid = session_id.strip()
            if not clean_sid or not re.match(r"^[a-zA-Z0-9_\-]{3,64}$", clean_sid):
                raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_SESSION_ID", "message": "Invalid session_id."})
            if not ctx.model_repo or not hasattr(ctx.model_repo, "get_agent_session_ownership"):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session ownership repository unavailable."},
                )
            own = ctx.model_repo.get_agent_session_ownership(session_id=clean_sid, tenant_id=principal.tenant_id)
            if own is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Authorized session not found for tenant."},
                )
            if own.get("lifecycle_state") not in ("RESERVED", "ACTIVE"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "error_code": "ERR_SESSION_NOT_ACTIVE",
                        "message": f"Session '{clean_sid}' is in state '{own.get('lifecycle_state')}' and cannot accept callers.",
                    },
                )
            try:
                resolve_authorized_agent_config(
                    tenant_id=principal.tenant_id,
                    agent_id=own["agent_id"],
                    model_repo=ctx.model_repo,
                    model_manager=ctx.model_manager,
                    strict_mode=ctx.strict_mode,
                )
            except AgentConfigurationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"error_code": "ERR_AGENT_UNAUTHORIZED", "message": str(exc)},
                ) from exc
            expected_room = f"{_tenant_room_prefix(principal.tenant_id)}{clean_sid}"
            if room is not None and room != expected_room:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"error_code": "ERR_ROOM_MISMATCH", "message": "Requested room does not match authorized session room."},
                )
            target_room = expected_room
        else:
            target_room = room or f"{_tenant_room_prefix(principal.tenant_id)}{uuid.uuid4().hex[:8]}"
            if not re.match(r"^[a-zA-Z0-9_\-]{3,64}$", target_room):
                raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_ROOM", "message": "Invalid room name."})
        target_identity = identity or f"caller-{uuid.uuid4().hex[:8]}"
        if not re.match(r"^[a-zA-Z0-9_\-]{3,64}$", target_identity):
            raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_IDENTITY", "message": "Invalid identity."})

        # Reservation-bound worker/session token admission enforcement:
        # rejects stale owners, unconfirmed takeovers, or wrong participant identity before minting a JWT.
        if call_sid is not None or owner_id is not None or fencing_generation is not None:
            if not call_sid or not owner_id or fencing_generation is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "error_code": "ERR_INCOMPLETE_RESERVATION_BINDING",
                        "message": "call_sid, owner_id, and fencing_generation must all be supplied together.",
                    },
                )
            repo = ctx.telephony_repo or getattr(app.state, "_dev_telephony_repo", None)
            clean_carrier = (carrier or "twilio").strip().lower()
            if repo is None or not hasattr(repo, "validate_stream_ownership"):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Reservation repository unavailable."},
                )
            ok_own, _, own_err = repo.validate_stream_ownership(
                principal.tenant_id,
                clean_carrier,
                call_sid,
                owner_id,
                expected_generation=int(fencing_generation),
                require_eviction_confirmed=True,
            )
            if not ok_own:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "error_code": "ERR_TAKEOVER_OR_OWNERSHIP_REJECTED",
                        "message": f"Stream token denied ({scrub_sensitive_string(str(own_err or 'INVALID'))}).",
                    },
                )
            expected_ident = build_livekit_participant_identity(
                principal.tenant_id, clean_carrier, call_sid, owner_id, int(fencing_generation)
            )
            if identity is not None and target_identity != expected_ident:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "error_code": "ERR_PARTICIPANT_IDENTITY_MISMATCH",
                        "message": "Requested LiveKit identity does not match durable generation-scoped identity.",
                    },
                )
            target_identity = expected_ident
            res_rec = repo.get_stream_reservation(principal.tenant_id, clean_carrier, call_sid)
            stored_room = getattr(res_rec, "livekit_room", None) if res_rec is not None else None
            expected_room = stored_room or build_livekit_room_name(principal.tenant_id, call_sid)
            if room is not None and target_room != expected_room:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "error_code": "ERR_ROOM_MISMATCH",
                        "message": "Requested LiveKit room does not match reservation room.",
                    },
                )
            elif room is None:
                target_room = expected_room
            return _issue_scoped_livekit_token(
                principal,
                target_room,
                target_identity,
                ttl_seconds=120,
                allow_verified_isolated_room=bool(stored_room and target_room == stored_room and target_room.startswith("nxrm-")),
            )

        return _issue_scoped_livekit_token(principal, target_room, target_identity)

    @app.post("/api/v1/runtime/voice/session")
    def create_voice_session(body: VoiceSessionCreateRequest, auth=Depends(auth_voice)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if ctx.model_repo and hasattr(ctx.model_repo, "get_agent"):
            agent = ctx.model_repo.get_agent(tenant_id, body.agent_id)
        elif ctx.control_store is not None:
            agent = ctx.control_store.get_agent(tenant_id, body.agent_id)
        else:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Agent repository unavailable."})
        if agent is None:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "ERR_AGENT_NOT_FOUND", "message": f"Agent '{body.agent_id}' not found for tenant."},
            )
        target_room = body.room or f"{_tenant_room_prefix(tenant_id)}{uuid.uuid4().hex[:8]}"
        target_identity = body.identity or f"caller-{uuid.uuid4().hex[:8]}"
        issued = _issue_scoped_livekit_token(principal, target_room, target_identity)
        issued["agent_id"] = body.agent_id
        return issued

    @app.post("/api/v1/edge/internal-token")
    def issue_edge_internal_token(body: Dict[str, Any], auth=Depends(auth_edge_token_mint)) -> Dict[str, Any]:
        """
        EDGE-GAP-1 D1: issue a one-time CarrierMediaEdge internal worker token.

        The edge HMAC secret never leaves the control plane. Requires the
        dedicated `edge:token:mint` permission AND principal binding: the
        authenticated principal subject must equal the requested `worker_id`
        (workers authenticate as themselves; a tenant user credential cannot
        mint impersonation tokens for arbitrary workers). Receives only a
        short-lived, nonce-bound token for an existing validated edge session
        + reservation owned by that worker; presented (Authorization header)
        to the edge internal URL.
        """
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, str(body.get("tenant_id") or ""))
        if str(body.get("worker_id") or "") != str(getattr(principal, "principal_id", "") or ""):
            raise HTTPException(status_code=403, detail={"error_code": "ERR_WORKER_BINDING_MISMATCH", "message": "Principal subject does not match requested worker_id."})
        public_url = ctx.carrier_edge_public_url or ""
        internal_url = ""
        if public_url:
            internal_url = (
                public_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1).rstrip("/")
                + "/edge/v1/internal/stream"
            )
        if ctx.strict_mode and internal_url.startswith("ws://"):
            raise HTTPException(status_code=503, detail={"error_code": "ERR_EDGE_URL_INSECURE", "message": "Refusing to issue edge token for plaintext ws:// internal URL in strict mode."})
        secret = ctx.carrier_edge_auth_secret
        if not secret:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_EDGE_SECRET_UNCONFIGURED", "message": "Carrier edge auth secret is not configured."})
        repo = ctx.telephony_repo or getattr(app.state, "_dev_telephony_repo", None)
        if repo is None:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Telephony repository unavailable."})
        carrier = str(body.get("carrier") or "").strip().lower()
        if carrier not in ("twilio", "exotel"):
            raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_CARRIER", "message": "carrier must be twilio or exotel."})
        try:
            generation = int(body.get("fencing_generation") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_GENERATION", "message": "fencing_generation must be an integer."})
        try:
            token, claims = issue_edge_internal_worker_token(
                repo,
                secret=secret,
                tenant_id=tenant_id,
                carrier=carrier,
                call_sid=str(body.get("call_sid") or ""),
                edge_session_id=str(body.get("edge_session_id") or ""),
                worker_id=str(body.get("worker_id") or ""),
                fencing_generation=generation,
            )
        except EdgeAuthorizationError as exc:
            raise HTTPException(
                status_code=403,
                detail={"error_code": "ERR_EDGE_AUTHORIZATION_REJECTED", "message": scrub_sensitive_string(str(exc))[:180]},
            )
        return {
            "token": token,
            "edge_session_id": claims.edge_session_id,
            "internal_url": internal_url,
            "generation": claims.fencing_generation,
            "expires_at": claims.exp,
            "worker_id": claims.worker_id,
        }

    # ------------------------------------------------------------------
    # Agents & Model Configuration (Tenant-Owned)
    # ------------------------------------------------------------------

    def _get_agent_store() -> Any:
        if ctx.model_repo and hasattr(ctx.model_repo, "get_agent"):
            return ctx.model_repo
        if ctx.control_store is not None:
            return ctx.control_store
        raise HTTPException(
            status_code=503,
            detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Agent repository unavailable."},
        )

    def _validate_agent_payload(tenant_id: str, agent_id: str, payload: Dict[str, Any]) -> None:
        model_id = payload.get("model_id")
        cred_mode = payload.get("credential_mode")
        mm = ctx.model_manager
        if mm is not None:
            catalog = getattr(mm, "catalog", {}) or {}
            if model_id is not None and (catalog or ctx.strict_mode):
                if model_id not in catalog:
                    raise HTTPException(
                        status_code=400,
                        detail={"error_code": "ERR_INVALID_MODEL", "message": f"Model '{model_id}' is not registered in catalog."},
                    )
                meta = catalog[model_id]
                if ctx.strict_mode and getattr(getattr(meta, "provider", None), "value", None) == "mock":
                    raise HTTPException(
                        status_code=400,
                        detail={"error_code": "ERR_INVALID_MODEL", "message": f"Mock model '{model_id}' is prohibited in strict mode."},
                    )
                vc_check = payload.get("voice_config") or {}
                requires_voice_cert = isinstance(vc_check, dict) and (
                    str(vc_check.get("channel") or "").strip().lower() == "voice"
                    or bool(vc_check.get("stt_provider"))
                    or bool(vc_check.get("tts_provider"))
                )
                if ctx.strict_mode and requires_voice_cert and not getattr(meta, "is_voice_certified", True):
                    raise HTTPException(
                        status_code=400,
                        detail={"error_code": "ERR_INVALID_MODEL", "message": f"Model '{model_id}' is not voice-certified."},
                    )
            allowlists = getattr(mm, "tenant_allowlists", {}) or {}
            if model_id is not None and tenant_id in allowlists and model_id not in allowlists[tenant_id]:
                raise HTTPException(
                    status_code=403,
                    detail={"error_code": "ERR_MODEL_NOT_ALLOWED", "message": f"Model '{model_id}' is not permitted for tenant."},
                )
            allowed_modes = getattr(mm, "tenant_allowed_credential_modes", {}) or {}
            if cred_mode is not None and tenant_id in allowed_modes and cred_mode not in allowed_modes[tenant_id]:
                raise HTTPException(
                    status_code=403,
                    detail={"error_code": "ERR_CREDENTIAL_MODE_NOT_ALLOWED", "message": f"Credential mode '{cred_mode}' is not permitted for tenant."},
                )

        vc = payload.get("voice_config")
        if vc is not None:
            if not isinstance(vc, dict):
                raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_CONFIG", "message": "voice_config must be a JSON object."})
            for seq_key in ("enabled_tools", "mcp_servers", "n8n_workflows"):
                if seq_key in vc and vc[seq_key] is not None:
                    val = vc[seq_key]
                    if not isinstance(val, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in val):
                        raise HTTPException(
                            status_code=400,
                            detail={"error_code": "ERR_INVALID_CONFIG", "message": f"voice_config.{seq_key} must be a list of non-empty strings."},
                        )
            if "n8n_workflow_policies" in vc and vc["n8n_workflow_policies"] is not None:
                try:
                    _parse_n8n_workflow_policies(
                        vc["n8n_workflow_policies"],
                        expected_tenant_id=tenant_id,
                        expected_agent_id=agent_id,
                    )
                except AgentConfigurationError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail={"error_code": "ERR_INVALID_WORKFLOW_POLICY", "message": str(exc)},
                    ) from exc
            if "n8n_webhook_url" in vc and vc["n8n_webhook_url"]:
                try:
                    validate_n8n_webhook_url(
                        str(vc["n8n_webhook_url"]),
                        allow_http_loopback=not ctx.strict_mode,
                        allow_private_network=not ctx.strict_mode,
                        require_https=ctx.strict_mode,
                    )
                except N8NWebhookSecurityError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail={"error_code": "ERR_INVALID_WEBHOOK_URL", "message": str(exc)},
                    ) from exc

    def _map_agent_repo_error(exc: Exception) -> HTTPException:
        if isinstance(exc, AgentConflictError):
            return HTTPException(status_code=409, detail={"error_code": "ERR_AGENT_CONFLICT", "message": str(exc)})
        if isinstance(exc, ValueError):
            return HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_AGENT_UPDATE", "message": str(exc)})
        if isinstance(exc, ModelPersistenceError):
            return HTTPException(status_code=404, detail={"error_code": "ERR_AGENT_NOT_FOUND", "message": str(exc)})
        return HTTPException(status_code=503, detail={"error_code": "ERR_STORAGE_FAILURE", "message": "Agent storage operation failed."})

    @app.post("/api/v1/agents/library/import")
    def import_agent_library(body: AgentLibraryImportRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        importer = AgentLibraryImporter(allowed_tools_allowlist=body.allowed_tools or None)
        report = importer.import_batch(
            tenant_id=tenant_id,
            definitions=body.definitions,
            existing_catalog=app.state.agent_library,
        )
        registered = app.state.agent_library.register_import(report)
        return {
            "tenant_id": tenant_id,
            "imported_count": registered,
            "duplicates_skipped": report.duplicates_skipped,
            "conflicts": report.conflicts,
            "rejected": report.rejected,
            "agents": [
                {
                    "agent_id": a.agent_id,
                    "name": a.name,
                    "category": a.category,
                    "version": a.version,
                    "enabled": a.enabled,
                    "requires_approval": a.requires_approval,
                    "risk_level": a.risk_level,
                    "approved_tools": list(a.approved_tools),
                    "blocked_tools": list(a.blocked_tools),
                }
                for a in report.imported
            ],
        }

    @app.get("/api/v1/agents/library")
    def search_agent_library(
        query: str = "",
        category: Optional[str] = None,
        tag: Optional[str] = None,
        include_disabled: bool = True,
        auth=Depends(auth_agent_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        matches = app.state.agent_library.search(
            tenant_id=principal.tenant_id,
            query=query,
            category=category,
            tag=tag,
            include_disabled=include_disabled,
        )
        return {
            "tenant_id": principal.tenant_id,
            "agents": [
                {
                    "agent_id": a.agent_id,
                    "name": a.name,
                    "description": a.description,
                    "category": a.category,
                    "tags": list(a.tags),
                    "skills": list(a.skills),
                    "version": a.version,
                    "enabled": a.enabled,
                    "requires_approval": a.requires_approval,
                    "risk_level": a.risk_level,
                }
                for a in matches
            ],
        }

    @app.post("/api/v1/agents/library/{agent_id}/activate")
    def activate_library_agent(
        agent_id: str,
        body: AgentLibraryActivateRequest,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        store = _get_agent_store()
        try:
            rec = app.state.agent_library.activate_agent(
                tenant_id=tenant_id,
                agent_id=agent_id,
                model_id=body.model_id,
                credential_mode=body.credential_mode,
                model_repo=store,
                actor_id=principal.principal_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_AGENT_NOT_FOUND", "message": str(exc)}) from exc
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"status": "activated", "agent": redact_agent_payload(rec)}

    @app.get("/api/v1/agents")
    def list_agents(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        store = _get_agent_store()
        try:
            items = store.list_agents(principal.tenant_id)
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"tenant_id": principal.tenant_id, "agents": [redact_agent_payload(i) for i in items]}

    @app.post("/api/v1/agents")
    def upsert_agent(body: AgentUpsertRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        payload = body.model_dump(exclude={"tenant_id", "description", "create_only"})
        if body.description is not None:
            vc = dict(payload.get("voice_config") or {})
            vc["description"] = body.description
            payload["voice_config"] = vc
        _validate_agent_payload(tenant_id, body.agent_id, payload)
        store = _get_agent_store()
        try:
            if body.create_only and hasattr(store, "create_agent"):
                record = store.create_agent(tenant_id, payload, actor_id=principal.principal_id)
            else:
                try:
                    record = store.upsert_agent(tenant_id, payload, actor_id=principal.principal_id)
                except TypeError:
                    record = store.upsert_agent(tenant_id, payload)
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"status": "saved", "agent": redact_agent_payload(record)}

    @app.get("/api/v1/agents/{agent_id}")
    def get_agent(agent_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        store = _get_agent_store()
        try:
            rec = store.get_agent(principal.tenant_id, agent_id)
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        if not rec:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_AGENT_NOT_FOUND", "message": "Agent not found for tenant."})
        return {"agent": redact_agent_payload(rec)}

    @app.put("/api/v1/agents/{agent_id}")
    @app.patch("/api/v1/agents/{agent_id}")
    def update_agent(agent_id: str, body: AgentUpdateRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        updates = body.model_dump(exclude_none=True, exclude={"tenant_id", "expected_version", "allow_disabled_update", "description"})
        _validate_agent_payload(tenant_id, agent_id, updates)
        store = _get_agent_store()
        if body.description is not None:
            vc = dict(updates.get("voice_config") or {})
            if "voice_config" not in updates:
                existing_rec = store.get_agent(tenant_id, agent_id)
                if existing_rec and isinstance(existing_rec.get("voice_config"), dict):
                    vc = dict(existing_rec["voice_config"])
            vc["description"] = body.description
            updates["voice_config"] = vc
        try:
            rec = store.update_agent(
                tenant_id,
                agent_id,
                updates,
                expected_version=body.expected_version,
                allow_disabled_update=body.allow_disabled_update,
                actor_id=principal.principal_id,
            )
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"status": "updated", "agent": redact_agent_payload(rec)}

    @app.post("/api/v1/agents/{agent_id}/enable")
    def enable_agent(agent_id: str, body: Optional[AgentToggleRequest] = None, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        req = body or AgentToggleRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        store = _get_agent_store()
        try:
            rec = store.set_agent_enabled(
                tenant_id,
                agent_id,
                enabled=True,
                expected_version=req.expected_version,
                actor_id=principal.principal_id,
            )
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"status": "enabled", "agent": redact_agent_payload(rec)}

    @app.post("/api/v1/agents/{agent_id}/disable")
    def disable_agent(agent_id: str, body: Optional[AgentToggleRequest] = None, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        req = body or AgentToggleRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        store = _get_agent_store()
        try:
            rec = store.set_agent_enabled(
                tenant_id,
                agent_id,
                enabled=False,
                expected_version=req.expected_version,
                actor_id=principal.principal_id,
            )
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"status": "disabled", "agent": redact_agent_payload(rec)}

    @app.post("/api/v1/agents/{agent_id}/revoke")
    def revoke_agent(agent_id: str, body: Optional[AgentRevokeRequest] = None, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        req = body or AgentRevokeRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        store = _get_agent_store()
        try:
            rec = store.revoke_agent(
                tenant_id,
                agent_id,
                reason=req.reason,
                expected_version=req.expected_version,
                actor_id=principal.principal_id,
            )
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"status": "revoked", "agent": redact_agent_payload(rec)}

    @app.get("/api/v1/agents/{agent_id}/status")
    def get_agent_status(agent_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        store = _get_agent_store()
        try:
            status_rec = store.get_agent_runtime_status(principal.tenant_id, agent_id)
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        if not status_rec:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_AGENT_NOT_FOUND", "message": "Agent not found for tenant."})
        return {"status": status_rec}

    @app.get("/api/v1/agents/{agent_id}/audit")
    def get_agent_audit(agent_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        store = _get_agent_store()
        try:
            events = store.list_agent_audit_events(principal.tenant_id, agent_id)
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        return {"tenant_id": principal.tenant_id, "agent_id": agent_id, "events": [redact_agent_payload(e) for e in events]}

    @app.get("/api/v1/agents/{agent_id}/workspace")
    def get_agent_workspace(agent_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        store = _get_agent_store()
        try:
            rec = store.get_agent(principal.tenant_id, agent_id)
        except Exception as exc:
            raise _map_agent_repo_error(exc) from exc
        if not rec:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_AGENT_NOT_FOUND", "message": "Agent not found for tenant."})
        return build_agent_workspace_snapshot(
            tenant_id=principal.tenant_id,
            agent_id=agent_id,
            agent_record=redact_agent_payload(rec),
            memory_store=app.state.agent_memory,
            scheduler=app.state.agent_scheduler,
        )

    @app.post("/api/v1/agents/{agent_id}/delegate")
    async def delegate_agent_task(
        agent_id: str,
        body: AgentDelegateRequest,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        store = _get_agent_store()

        async def _default_specialist_executor(cfg, prompt, _ctx):
            if ctx.model_manager is not None and hasattr(ctx.model_manager, "execute_chat_with_fallback"):
                from src.core.model_manager import ChatRequest
                req = ChatRequest(
                    messages=[
                        {"role": "system", "content": cfg.system_prompt},
                        {"role": "user", "content": prompt},
                    ],
                    model_id=cfg.model_id,
                    tenant_id=cfg.tenant_id,
                    agent_id=cfg.agent_id,
                    credential_mode=cfg.credential_mode,
                )
                resp = await ctx.model_manager.execute_chat_with_fallback(
                    req,
                    fallback_candidates=list(getattr(cfg, "fallback_models", ()) or ()) or None,
                )
                usage_obj = getattr(resp, "usage", None)
                total_toks = int(
                    getattr(resp, "total_tokens", 0)
                    or (int(getattr(usage_obj, "input_tokens", 0) or 0) + int(getattr(usage_obj, "output_tokens", 0) or 0))
                )
                return SpecialistOutput(
                    summary=str(getattr(resp, "content", None) or getattr(resp, "text", None) or ""),
                    evidence=[f"model:{getattr(resp, 'model_id', cfg.model_id)}"],
                    tokens_used=total_toks,
                    cost_usd=float(getattr(resp, "cost_usd", 0.0) or 0.0),
                    model_id=str(getattr(resp, "model_id", cfg.model_id)),
                )
            if ctx.model_manager is not None and hasattr(ctx.model_manager, "chat_completion"):
                resp = await ctx.model_manager.chat_completion(
                    tenant_id=cfg.tenant_id,
                    model_id=cfg.model_id,
                    messages=[
                        {"role": "system", "content": cfg.system_prompt},
                        {"role": "user", "content": prompt},
                    ],
                )
                text = str(getattr(resp, "text", None) or getattr(resp, "content", None) or "")
                return SpecialistOutput(
                    summary=text,
                    evidence=[f"model:{cfg.model_id}"],
                    tokens_used=int(getattr(resp, "total_tokens", 0) or 0),
                    cost_usd=float(getattr(resp, "cost_usd", 0.0) or 0.0),
                    model_id=cfg.model_id,
                )
            raise RuntimeError("No specialist executor or ModelManager chat_completion configured.")

        specialist_exec = getattr(app.state, "delegation_specialist_executor", None) or _default_specialist_executor
        reviewer_exec = getattr(app.state, "delegation_reviewer_executor", None)
        orchestrator = getattr(app.state, "multi_agent_orchestrator", None)
        if orchestrator is None:
            orchestrator = MultiAgentOrchestrator(
                model_repo=store,
                model_manager=ctx.model_manager,
                specialist_executor=specialist_exec,
                reviewer_executor=reviewer_exec,
                strict_mode=ctx.strict_mode,
            )
            app.state.multi_agent_orchestrator = orchestrator

        try:
            rec = await orchestrator.delegate_task(
                tenant_id=tenant_id,
                parent_agent_id=agent_id,
                specialist_agent_id=body.specialist_agent_id,
                task_prompt=body.task_prompt,
                idempotency_key=body.idempotency_key,
                reviewer_agent_id=body.reviewer_agent_id,
                timeout_seconds=body.timeout_seconds,
                max_tokens=body.max_tokens,
                max_cost_usd=body.max_cost_usd,
                requires_approval=body.requires_approval,
                approved=body.approved,
            )
        except DelegationApprovalRequiredError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_DELEGATION_APPROVAL_REQUIRED", "message": str(exc)}) from exc
        except DelegationCycleOrDepthError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_DELEGATION_POLICY", "message": str(exc)}) from exc
        except DelegationBudgetExceededError as exc:
            raise HTTPException(status_code=402, detail={"error_code": "ERR_DELEGATION_BUDGET_EXCEEDED", "message": str(exc)}) from exc
        except AgentConfigurationError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_AGENT_UNAUTHORIZED", "message": str(exc)}) from exc
        except DelegationError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_DELEGATION_BLOCKED", "message": str(exc)}) from exc

        return {
            "delegation_id": rec.delegation_id,
            "tenant_id": rec.tenant_id,
            "parent_agent_id": rec.parent_agent_id,
            "specialist_agent_id": rec.specialist_agent_id,
            "status": rec.status.value,
            "review_passed": rec.review_passed,
            "error": rec.error,
            "output": (
                {
                    "summary": rec.specialist_output.summary,
                    "evidence": rec.specialist_output.evidence,
                    "tokens_used": rec.specialist_output.tokens_used,
                    "cost_usd": rec.specialist_output.cost_usd,
                }
                if rec.specialist_output
                else None
            ),
        }

    @app.post("/api/v1/agents/{agent_id}/media-workflow")
    async def run_agent_media_workflow_api(
        agent_id: str,
        body: AgentMediaWorkflowRequest,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        store = _get_agent_store()
        from src.tools.media_tools import MEDIA_TOOL_NAMES, register_media_tools_in_mcp, run_agent_media_workflow
        from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry

        bridge = ctx.mcp_bridge
        if bridge is None:
            reg = TenantScopedMCPRegistry()
            register_media_tools_in_mcp(
                registry=reg,
                tenant_id=tenant_id,
                coordinator=app.state.media_coordinator,
                memory_store=app.state.agent_memory,
            )
            bridge = MCPToolBridge(enabled_tools=list(MEDIA_TOOL_NAMES), registry=reg, strict_mode=ctx.strict_mode)
        elif getattr(bridge, "registry", None) is not None:
            register_media_tools_in_mcp(
                registry=bridge.registry,
                tenant_id=tenant_id,
                coordinator=app.state.media_coordinator,
                memory_store=app.state.agent_memory,
            )

        try:
            return await run_agent_media_workflow(
                tenant_id=tenant_id,
                agent_id=agent_id,
                session_id=body.session_id,
                title=body.title,
                script_text=body.script_text,
                mcp_bridge=bridge,
                model_repo=store,
                coordinator=app.state.media_coordinator,
                worker=getattr(app.state, "media_worker", None),
                visual_kind=body.visual_kind,
                generate_voiceover=body.generate_voiceover,
                user_confirmed=body.user_confirmed,
                idempotency_key=body.idempotency_key,
            )
        except AgentConfigurationError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_AGENT_UNAUTHORIZED", "message": str(exc)}) from exc

    # ------------------------------------------------------------------
    # Runtime Worker Orchestration & Capacity Endpoints (Tenant-Owned)
    # ------------------------------------------------------------------

    @app.get("/api/v1/runtime/workers")
    def list_runtime_workers(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not hasattr(ctx.model_repo, "get_runtime_orchestration_status"):
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Runtime worker repository unavailable."},
            )
        return ctx.model_repo.get_runtime_orchestration_status(principal.tenant_id)

    @app.post("/api/v1/runtime/workers/assign")
    def assign_runtime_session(body: WorkerAssignRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if not ctx.model_repo or not hasattr(ctx.model_repo, "assign_session_to_worker"):
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Runtime worker repository unavailable."},
            )
        try:
            res = ctx.model_repo.assign_session_to_worker(
                session_id=body.session_id,
                tenant_id=tenant_id,
                agent_id=body.agent_id,
                worker_id=body.worker_id,
                required_capabilities=body.required_capabilities,
                lease_ttl_sec=body.lease_ttl_sec,
                actor_id=principal.principal_id,
            )
            return {"status": "assigned", "assignment": res}
        except WorkerCapacityError as exc:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_NO_ELIGIBLE_WORKER", "message": str(exc)}) from exc
        except (SessionOwnershipError, WorkerRegistryError) as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_ASSIGNMENT_REJECTED", "message": str(exc)}) from exc

    @app.post("/api/v1/runtime/workers/{worker_id}/drain")
    def drain_runtime_worker(worker_id: str, body: Optional[WorkerDrainRequest] = None, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        req = body or WorkerDrainRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        if not ctx.model_repo or not hasattr(ctx.model_repo, "transition_worker_state"):
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Runtime worker repository unavailable."},
            )
        try:
            rec = ctx.model_repo.transition_worker_state(
                worker_id=worker_id,
                tenant_id=tenant_id,
                target_state="DRAINING",
                expected_version=req.expected_version,
                actor_id=principal.principal_id,
            )
            return {"status": "draining", "worker": rec}
        except WorkerRegistryError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_WORKER_TRANSITION", "message": str(exc)}) from exc

    @app.post("/api/v1/runtime/workers/reconcile")
    def reconcile_runtime_workers(auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not hasattr(ctx.model_repo, "reconcile_stale_workers_and_sessions"):
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Runtime worker repository unavailable."},
            )
        res = ctx.model_repo.reconcile_stale_workers_and_sessions(
            tenant_id=principal.tenant_id,
            maintenance_actor=principal.principal_id,
        )
        return {"status": "reconciled", **res}

    # ------------------------------------------------------------------
    # User-Facing Voice Session API (Tenant & Agent Scoped)
    # ------------------------------------------------------------------

    @app.post("/api/v1/sessions")
    def start_voice_session(body: VoiceSessionStartRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if not ctx.model_repo or not hasattr(ctx.model_repo, "assign_session_to_worker"):
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."},
            )
        if (ctx.require_livekit_dispatch or is_strict_environment()) and ctx.session_dispatcher is None:
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_DISPATCHER_UNCONFIGURED", "message": "Production LiveKit session dispatcher is not configured."},
            )
        try:
            agent_cfg = resolve_authorized_agent_config(
                tenant_id=tenant_id,
                agent_id=body.agent_id,
                model_repo=ctx.model_repo,
                model_manager=ctx.model_manager,
                strict_mode=ctx.strict_mode,
            )
        except AgentConfigurationError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_AGENT_UNAUTHORIZED", "message": str(exc)}) from exc

        session_id = body.session_id or f"vs-{uuid.uuid4().hex[:16]}"
        try:
            assignment = ctx.model_repo.assign_session_to_worker(
                session_id=session_id,
                tenant_id=tenant_id,
                agent_id=agent_cfg.agent_id,
                required_capabilities=body.required_capabilities,
                actor_id=principal.principal_id,
            )
        except WorkerCapacityError as exc:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_NO_ELIGIBLE_WORKER", "message": str(exc)}) from exc
        except (SessionOwnershipError, WorkerRegistryError) as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_SESSION_CONFLICT", "message": str(exc)}) from exc

        livekit_room = f"{_tenant_room_prefix(tenant_id)}{session_id}"
        dispatch_payload = {
            "session_id": assignment["session_id"],
            "tenant_id": tenant_id,
            "agent_id": agent_cfg.agent_id,
            "worker_id": assignment["worker_id"],
            "livekit_room": livekit_room,
            "fencing_generation": assignment["fencing_generation"],
        }
        if ctx.session_dispatcher is not None:
            try:
                ctx.session_dispatcher(dispatch_payload)
            except Exception as exc:
                try:
                    ctx.model_repo.release_worker_session(
                        session_id=session_id,
                        tenant_id=tenant_id,
                        agent_id=agent_cfg.agent_id,
                        worker_id=assignment["worker_id"],
                        reason=f"DISPATCH_FAILED:{type(exc).__name__}",
                        mark_failed=True,
                    )
                except Exception:
                    pass
                raise HTTPException(
                    status_code=503,
                    detail={"error_code": "ERR_SESSION_DISPATCH_FAILED", "message": "Failed to dispatch voice session to worker."},
                ) from exc

        if hasattr(ctx.model_repo, "append_voice_event"):
            ctx.model_repo.append_voice_event(
                tenant_id=tenant_id,
                agent_id=agent_cfg.agent_id,
                session_id=session_id,
                idempotency_key=f"api-start-{session_id}",
                event_type="session_created",
                payload={"actor_id": principal.principal_id, "worker_id": assignment["worker_id"]},
            )
        return {
            "session": {
                "session_id": assignment["session_id"],
                "tenant_id": tenant_id,
                "agent_id": agent_cfg.agent_id,
                "worker_id": assignment["worker_id"],
                "lifecycle_state": assignment["lifecycle_state"],
                "fencing_generation": assignment["fencing_generation"],
                "livekit_room": livekit_room,
            }
        }

    @app.get("/api/v1/sessions/{session_id}")
    def get_voice_session(session_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not hasattr(ctx.model_repo, "get_agent_session_ownership"):
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."})
        own = ctx.model_repo.get_agent_session_ownership(session_id=session_id, tenant_id=principal.tenant_id)
        if not own:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Session not found for tenant."})
        return {"session": own}

    @app.post("/api/v1/sessions/{session_id}/end")
    def end_voice_session(session_id: str, body: Optional[VoiceSessionEndRequest] = None, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        req = body or VoiceSessionEndRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        if not ctx.model_repo or not hasattr(ctx.model_repo, "get_agent_session_ownership"):
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."})
        if (ctx.require_livekit_dispatch or is_strict_environment()) and ctx.session_terminator is None:
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_TERMINATOR_UNCONFIGURED", "message": "Production LiveKit session terminator is not configured."},
            )
        own = ctx.model_repo.get_agent_session_ownership(session_id=session_id, tenant_id=tenant_id)
        if not own:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Session not found for tenant."})
        res = ctx.model_repo.release_worker_session(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id=own["agent_id"],
            worker_id=own["worker_id"],
            reason=req.reason,
        )
        if ctx.session_terminator is not None:
            try:
                ctx.session_terminator(tenant_id, session_id)
            except Exception:
                pass
        if hasattr(ctx.model_repo, "append_voice_event"):
            ctx.model_repo.append_voice_event(
                tenant_id=tenant_id,
                agent_id=own["agent_id"],
                session_id=session_id,
                idempotency_key=f"api-end-{session_id}",
                event_type="session_ended",
                payload={"actor_id": principal.principal_id, "reason": req.reason},
            )
        return {"status": "ended", "session": res}

    @app.get("/api/v1/sessions/{session_id}/history")
    def get_voice_session_history_api(session_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not hasattr(ctx.model_repo, "get_voice_session_history"):
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."})
        hist = ctx.model_repo.get_voice_session_history(tenant_id=principal.tenant_id, session_id=session_id)
        if hist is None:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Session not found for tenant."})
        return hist

    # ------------------------------------------------------------------
    # Text-Agent Conversation API (Tenant & Agent Scoped, Voice Isolated)
    # ------------------------------------------------------------------

    @app.get("/api/v1/text/sessions")
    def list_text_sessions_api(
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        include_ended: bool = Query(default=True),
        auth=Depends(auth_agent_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not hasattr(ctx.model_repo, "list_text_sessions"):
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."},
            )
        return ctx.model_repo.list_text_sessions(
            tenant_id=principal.tenant_id,
            limit=limit,
            offset=offset,
            include_ended=include_ended,
        )

    @app.post("/api/v1/text/sessions")
    def start_text_session(body: TextSessionStartRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if not ctx.model_repo or not hasattr(ctx.model_repo, "reserve_agent_session"):
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."},
            )
        try:
            agent_cfg = resolve_authorized_agent_config(
                tenant_id=tenant_id,
                agent_id=body.agent_id,
                model_repo=ctx.model_repo,
                model_manager=ctx.model_manager,
                strict_mode=ctx.strict_mode,
                require_voice_certified=False,
            )
        except AgentConfigurationError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_AGENT_UNAUTHORIZED", "message": str(exc)}) from exc

        session_id = body.session_id or f"ts-{uuid.uuid4().hex[:16]}"
        try:
            own = ctx.model_repo.reserve_agent_session(
                session_id=session_id,
                tenant_id=tenant_id,
                agent_id=agent_cfg.agent_id,
                worker_id="text-control-plane",
                require_active_agent=True,
            )
        except SessionOwnershipError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_SESSION_CONFLICT", "message": str(exc)}) from exc

        if hasattr(ctx.model_repo, "append_voice_event"):
            ctx.model_repo.append_voice_event(
                tenant_id=tenant_id,
                agent_id=agent_cfg.agent_id,
                session_id=session_id,
                idempotency_key=f"api-text-start-{session_id}",
                event_type="text_session_created",
                payload={"actor_id": principal.principal_id, "channel": "text"},
            )
        return {
            "session": {
                "session_id": own["session_id"],
                "tenant_id": tenant_id,
                "agent_id": agent_cfg.agent_id,
                "model_id": agent_cfg.model_id,
                "credential_mode": agent_cfg.credential_mode,
                "lifecycle_state": own["lifecycle_state"],
                "channel": "text",
            }
        }

    @app.post("/api/v1/text/sessions/{session_id}/messages")
    async def post_text_session_message(
        session_id: str,
        body: TextMessageRequest,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, raw_token = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        from src.core.text_agent import TextAgentError, execute_text_agent_turn
        try:
            return await execute_text_agent_turn(
                tenant_id=tenant_id,
                session_id=session_id,
                user_message=body.message,
                actor_id=principal.principal_id,
                raw_token=raw_token,
                model_repo=ctx.model_repo,
                model_manager=ctx.model_manager,
                mcp_bridge=ctx.mcp_bridge,
                n8n_bridge=ctx.n8n_bridge,
                strict_mode=ctx.strict_mode,
                idempotency_key=body.idempotency_key,
            )
        except TextAgentError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error_code": exc.error_code, "message": exc.message},
            ) from exc

    @app.post("/api/v1/text/sessions/{session_id}/messages/agui")
    async def post_text_session_message_agui(
        session_id: str,
        body: TextMessageRequest,
        request: Request,
        auth=Depends(auth_agent_write),
    ) -> StreamingResponse:
        principal, raw_token = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        from src.core.text_agent import TextAgentError, execute_text_agent_turn
        try:
            turn_result = await execute_text_agent_turn(
                tenant_id=tenant_id,
                session_id=session_id,
                user_message=body.message,
                actor_id=principal.principal_id,
                raw_token=raw_token,
                model_repo=ctx.model_repo,
                model_manager=ctx.model_manager,
                mcp_bridge=ctx.mcp_bridge,
                n8n_bridge=ctx.n8n_bridge,
                strict_mode=ctx.strict_mode,
                idempotency_key=body.idempotency_key,
            )
        except TextAgentError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error_code": exc.error_code, "message": exc.message},
            ) from exc

        last_event_id = request.headers.get("Last-Event-ID")
        agent_id = str(turn_result.get("agent_id") or "unknown")
        events = AGUIEventAdapter.from_text_turn_result(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id=session_id,
            run_id=turn_result.get("turn_key"),
            turn_result=turn_result,
            last_event_id=last_event_id,
        )

        async def _stream():
            for evt in events:
                if await request.is_disconnected():
                    break
                yield evt.to_sse()

        return StreamingResponse(_stream(), media_type="text/event-stream")

    @app.get("/api/v1/text/sessions/{session_id}/history")
    def get_text_session_history_api(session_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not hasattr(ctx.model_repo, "get_voice_session_history"):
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."})
        hist = ctx.model_repo.get_voice_session_history(tenant_id=principal.tenant_id, session_id=session_id)
        if hist is None:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Session not found for tenant."})

        # Build sanitized durable batch summaries without exposing encrypted arguments or nonces
        completed_turn_keys = {
            str(e.get("payload", {}).get("turn_key"))
            for e in (hist.get("events") or [])
            if e.get("event_type") in ("text_turn_completed", "text_batch_continued")
            and isinstance(e.get("payload"), dict)
            and e["payload"].get("turn_key")
        }
        sess_active = str((hist.get("session") or {}).get("lifecycle_state") or "") in ("RESERVED", "ACTIVE")
        batches: List[Dict[str, Any]] = []
        for evt in hist.get("events") or []:
            if evt.get("event_type") != "text_tool_intent_batch" or not isinstance(evt.get("payload"), dict):
                continue
            p = evt["payload"]
            t_key = str(p.get("turn_key") or "")
            r_idx = int(p.get("round_idx") or 0)
            if not t_key:
                continue
            intent_rows: List[Dict[str, Any]] = []
            statuses: List[str] = []
            for item in sorted(p.get("intents") or [], key=lambda it: int(it.get("index") or 0)):
                ex_id = str(item.get("tool_execution_id") or "")
                rec = (
                    ctx.model_repo.get_tool_execution_record(principal.tenant_id, ex_id)
                    if hasattr(ctx.model_repo, "get_tool_execution_record")
                    else None
                )
                st = str((rec or {}).get("status") or "PENDING").upper()
                reconcile_req = bool((rec or {}).get("reconciliation_required"))
                if reconcile_req and st != "UNKNOWN":
                    st = "UNKNOWN"
                statuses.append(st)
                intent_rows.append(
                    {
                        "index": int(item.get("index") or 0),
                        "tool_execution_id": ex_id,
                        "tool_name": str(item.get("tool_name") or ""),
                        "status": st,
                        "reconciliation_required": reconcile_req,
                    }
                )
            if any(s in ("UNKNOWN", "EXECUTING") for s in statuses):
                b_status = "UNKNOWN_RECONCILIATION_REQUIRED"
                can_cont = False
            elif any(s == "PENDING_APPROVAL" for s in statuses):
                b_status = "WAITING_HUMAN_APPROVAL"
                can_cont = False
            elif any(s == "FAILED" for s in statuses):
                b_status = "FAILED"
                can_cont = False
            elif t_key in completed_turn_keys and all(s == "COMMITTED" for s in statuses):
                b_status = "COMPLETED"
                can_cont = False
            elif any(s == "PENDING" for s in statuses) or (all(s == "COMMITTED" for s in statuses) and t_key not in completed_turn_keys):
                b_status = "CONTINUABLE"
                can_cont = sess_active
            else:
                b_status = "COMPLETED"
                can_cont = False

            batches.append(
                {
                    "turn_key": t_key,
                    "round_idx": r_idx,
                    "batch_status": b_status,
                    "can_continue": can_cont,
                    "intents": intent_rows,
                }
            )
        hist["batches"] = batches
        return hist

    @app.post("/api/v1/text/sessions/{session_id}/batches/continue")
    async def continue_text_session_batch(
        session_id: str,
        body: TextBatchContinueRequest,
        auth=Depends(auth_tool_execute),
    ) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        from src.core.observability import scrub_sensitive_string
        from src.core.text_agent import TextAgentError, continue_text_tool_intent_batch

        try:
            return await continue_text_tool_intent_batch(
                tenant_id=tenant_id,
                session_id=session_id,
                turn_key=body.turn_key,
                round_idx=body.round_idx,
                actor_id=principal.principal_id,
                model_repo=ctx.model_repo,
                model_manager=ctx.model_manager,
                mcp_bridge=ctx.mcp_bridge,
                n8n_bridge=ctx.n8n_bridge,
                strict_mode=ctx.strict_mode,
            )
        except TextAgentError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error_code": exc.error_code, "message": scrub_sensitive_string(exc.message)},
            ) from exc

    @app.post("/api/v1/text/sessions/{session_id}/end")
    def end_text_session(
        session_id: str,
        body: Optional[TextSessionEndRequest] = None,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        req = body or TextSessionEndRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        if not ctx.model_repo or not hasattr(ctx.model_repo, "get_agent_session_ownership"):
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Session repository unavailable."})
        own = ctx.model_repo.get_agent_session_ownership(session_id=session_id, tenant_id=tenant_id)
        if not own:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Session not found for tenant."})
        res = ctx.model_repo.terminate_agent_session(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id=own["agent_id"],
            worker_id=own["worker_id"],
            reason=req.reason,
        )
        if hasattr(ctx.model_repo, "append_voice_event"):
            ctx.model_repo.append_voice_event(
                tenant_id=tenant_id,
                agent_id=own["agent_id"],
                session_id=session_id,
                idempotency_key=f"api-text-end-{session_id}",
                event_type="text_session_ended",
                payload={"actor_id": principal.principal_id, "reason": req.reason},
            )
        return {"status": "ended", "session": res}

    @app.post("/api/v1/text/sessions/{session_id}/plan")
    async def create_text_session_plan(
        session_id: str,
        body: Dict[str, Any],
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, raw_token = auth
        tenant_id = enforce_tenant_match(principal, body.get("tenant_id"))
        agent_id = body.get("agent_id")
        if ctx.model_repo and hasattr(ctx.model_repo, "get_agent_session_ownership"):
            own = ctx.model_repo.get_agent_session_ownership(session_id=session_id, tenant_id=tenant_id)
            if not own:
                raise HTTPException(
                    status_code=404,
                    detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Session not found for tenant."},
                )
            agent_id = own["agent_id"]
        if not agent_id:
            raise HTTPException(
                status_code=400,
                detail={"error_code": "ERR_AGENT_REQUIRED", "message": "agent_id is required."},
            )
        engine = app.state.conversational_engine
        if getattr(app.state, "multi_agent_orchestrator", None) is not None and engine.multi_agent_orchestrator is None:
            engine.multi_agent_orchestrator = app.state.multi_agent_orchestrator
        try:
            return await engine.analyze_and_plan(
                tenant_id=tenant_id,
                agent_id=str(agent_id),
                session_id=session_id,
                user_message=str(body.get("message") or ""),
                idempotency_key=body.get("idempotency_key"),
                explicit_steps=body.get("steps"),
                cost_limit_usd=body.get("cost_limit_usd"),
                auto_approve=bool(body.get("auto_approve", False)),
                request_token=raw_token,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"error_code": "ERR_PLAN_INVALID", "message": str(exc)},
            ) from exc

    @app.get("/api/v1/text/sessions/{session_id}/plans")
    async def list_text_session_plans(
        session_id: str,
        auth=Depends(auth_agent_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        plans = await app.state.conversational_engine.list_session_plans(principal.tenant_id, session_id)
        return {"plans": plans, "count": len(plans)}

    @app.get("/api/v1/text/sessions/{session_id}/plans/{plan_id}")
    async def get_text_session_plan(
        session_id: str,
        plan_id: str,
        auth=Depends(auth_agent_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        try:
            plan = await app.state.conversational_engine.resume_or_get_plan(principal.tenant_id, plan_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_TENANT_FORBIDDEN", "message": str(exc)}) from exc
        if plan is None or plan.session_id != session_id:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_PLAN_NOT_FOUND", "message": "Execution plan not found."})
        return {"plan": plan.to_dict()}

    @app.post("/api/v1/text/sessions/{session_id}/plans/{plan_id}/approve")
    async def approve_text_session_plan(
        session_id: str,
        plan_id: str,
        body: Optional[Dict[str, Any]] = None,
        auth=Depends(auth_tool_approve),
    ) -> Dict[str, Any]:
        principal, raw_token = auth
        req = body or {}
        tenant_id = enforce_tenant_match(principal, req.get("tenant_id"))
        try:
            existing = await app.state.conversational_engine.resume_or_get_plan(tenant_id, plan_id)
            if existing is None or existing.session_id != session_id:
                raise HTTPException(status_code=404, detail={"error_code": "ERR_PLAN_NOT_FOUND", "message": "Execution plan not found."})
            plan = await app.state.conversational_engine.approve_plan(
                tenant_id=tenant_id,
                plan_id=plan_id,
                approved_by=principal.principal_id,
                decision=str(req.get("decision") or "approve"),
                reason=str(req.get("reason") or ""),
                approval_token=raw_token,
            )
            return {"plan": plan.to_dict()}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_TENANT_FORBIDDEN", "message": str(exc)}) from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_PLAN_APPROVAL", "message": str(exc)}) from exc

    @app.post("/api/v1/text/sessions/{session_id}/plans/{plan_id}/execute")
    async def execute_text_session_plan(
        session_id: str,
        plan_id: str,
        body: Optional[Dict[str, Any]] = None,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, raw_token = auth
        req = body or {}
        tenant_id = enforce_tenant_match(principal, req.get("tenant_id"))
        engine = app.state.conversational_engine
        if getattr(app.state, "multi_agent_orchestrator", None) is not None and engine.multi_agent_orchestrator is None:
            engine.multi_agent_orchestrator = app.state.multi_agent_orchestrator
        try:
            existing = await engine.resume_or_get_plan(tenant_id, plan_id)
            if existing is None or existing.session_id != session_id:
                raise HTTPException(status_code=404, detail={"error_code": "ERR_PLAN_NOT_FOUND", "message": "Execution plan not found."})
            auth_cfg = None
            if ctx.model_repo and hasattr(ctx.model_repo, "get_agent"):
                agent_rec = ctx.model_repo.get_agent(tenant_id, existing.agent_id)
                if agent_rec:
                    from src.core.agent_config import AgentConfigurationError, resolve_authorized_agent_config
                    try:
                        auth_cfg = resolve_authorized_agent_config(
                            tenant_id=tenant_id,
                            agent_id=existing.agent_id,
                            model_repo=ctx.model_repo,
                            model_manager=ctx.model_manager,
                            strict_mode=ctx.strict_mode,
                            require_voice_certified=False,
                            agent_record=agent_rec,
                        )
                    except AgentConfigurationError as exc:
                        raise HTTPException(status_code=403, detail={"error_code": "ERR_AGENT_UNAUTHORIZED", "message": str(exc)}) from exc
            plan = await engine.execute_plan(
                tenant_id=tenant_id,
                plan_id=plan_id,
                cost_limit_usd=req.get("cost_limit_usd"),
                authorized_config=auth_cfg,
                request_token=raw_token,
            )
            return {"plan": plan.to_dict()}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_TENANT_FORBIDDEN", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_PLAN_RECONCILIATION_REQUIRED", "message": str(exc)}) from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_PLAN_EXECUTION", "message": str(exc)}) from exc

    @app.get("/api/v1/external/channels")
    def list_external_channels(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        channels = app.state.agent_reach.discover_channels(principal.tenant_id)
        return {
            "channels": channels,
            "summary": {
                "total": len(channels),
                "installed_count": sum(1 for c in channels if c.get("installed")),
                "ready_count": sum(1 for c in channels if str(c.get("health", "")).startswith("ready")),
                "missing_dependency_count": sum(1 for c in channels if c.get("health") == "missing_dependency"),
                "auth_required_count": sum(1 for c in channels if c.get("health") == "auth_required"),
            },
            "recent_executions": app.state.agent_reach.list_recent_executions(principal.tenant_id),
        }

    @app.post("/api/v1/external/channels/{channel_id}/toggle")
    def toggle_external_channel(
        channel_id: str,
        body: Dict[str, Any],
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.get("tenant_id"))
        try:
            channel = app.state.agent_reach.set_channel_enabled(
                tenant_id,
                channel_id,
                bool(body.get("enabled", True)),
            )
            return {"channel": channel}
        except ValueError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_CHANNEL_NOT_FOUND", "message": str(exc)}) from exc

    @app.get("/api/v1/memory/health")
    def get_mem0_health(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        _ = auth
        return app.state.mem0.get_memory_health()

    @app.get("/api/v1/memory")
    def list_or_search_mem0(
        scope: str = Query(default="user"),
        query: Optional[str] = Query(default=None),
        agent_id: Optional[str] = Query(default=None),
        session_id: Optional[str] = Query(default=None),
        limit: int = Query(default=10, ge=1, le=50),
        auth=Depends(auth_agent_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        try:
            if query and query.strip():
                items = app.state.mem0.search_memory(
                    tenant_id=principal.tenant_id,
                    query=query,
                    scopes=(scope,),
                    user_id=principal.principal_id,
                    agent_id=agent_id,
                    session_id=session_id,
                    limit=limit,
                )
            else:
                items = app.state.mem0.list_memories(
                    tenant_id=principal.tenant_id,
                    scope=scope,
                    user_id=principal.principal_id,
                    agent_id=agent_id,
                    session_id=session_id,
                )
            return {"memories": items, "count": len(items), "health": app.state.mem0.get_memory_health()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_MEMORY_QUERY", "message": str(exc)}) from exc

    @app.post("/api/v1/memory")
    def add_mem0_record(body: Dict[str, Any], auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.get("tenant_id"))
        try:
            res = app.state.mem0.add_memory(
                tenant_id=tenant_id,
                scope=str(body.get("scope") or "user"),
                content=str(body.get("content") or ""),
                user_id=principal.principal_id,
                agent_id=body.get("agent_id"),
                session_id=body.get("session_id"),
                metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
            )
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_MEMORY_INVALID", "message": str(exc)}) from exc

    @app.put("/api/v1/memory/{memory_id}")
    def update_mem0_record(memory_id: str, body: Dict[str, Any], auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.get("tenant_id"))
        try:
            updated = app.state.mem0.update_memory(
                tenant_id=tenant_id,
                scope=str(body.get("scope") or "user"),
                memory_id=memory_id,
                content=str(body.get("content") or ""),
                user_id=principal.principal_id,
                agent_id=body.get("agent_id"),
                session_id=body.get("session_id"),
            )
            if updated is None:
                raise HTTPException(status_code=404, detail={"error_code": "ERR_MEMORY_NOT_FOUND", "message": "Memory not found."})
            return {"memory": updated}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_MEMORY_INVALID", "message": str(exc)}) from exc

    @app.delete("/api/v1/memory/{memory_id}")
    def delete_mem0_record(
        memory_id: str,
        scope: str = Query(default="user"),
        agent_id: Optional[str] = Query(default=None),
        session_id: Optional[str] = Query(default=None),
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        try:
            deleted = app.state.mem0.delete_memory(
                tenant_id=principal.tenant_id,
                scope=scope,
                memory_id=memory_id,
                user_id=principal.principal_id,
                agent_id=agent_id,
                session_id=session_id,
            )
            if not deleted:
                raise HTTPException(status_code=404, detail={"error_code": "ERR_MEMORY_NOT_FOUND", "message": "Memory not found."})
            return {"deleted": True, "memory_id": memory_id}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_MEMORY_INVALID", "message": str(exc)}) from exc

    @app.post("/api/v1/memory/policy")
    def set_mem0_user_policy(body: Dict[str, Any], auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.get("tenant_id"))
        enabled = bool(body.get("enabled", True))
        app.state.mem0.set_user_memory_enabled(tenant_id, principal.principal_id, enabled)
        return {"tenant_id": tenant_id, "user_id": principal.principal_id, "enabled": enabled}

    @app.get("/api/v1/models")
    def list_model_configs(auth=Depends(auth_model_read)) -> Dict[str, Any]:
        principal, _ = auth
        if ctx.model_repo and hasattr(ctx.model_repo, "list_model_configs"):
            items = ctx.model_repo.list_model_configs(principal.tenant_id)
        elif ctx.control_store is not None:
            items = ctx.control_store.list_model_configs(principal.tenant_id)
        else:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model configuration repository unavailable."})
        return {"tenant_id": principal.tenant_id, "models": items}

    @app.put("/api/v1/models/config")
    def upsert_model_config(body: ModelConfigUpsertRequest, auth=Depends(auth_model_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        payload = body.model_dump(exclude={"tenant_id"})
        if ctx.model_repo and hasattr(ctx.model_repo, "upsert_model_config"):
            rec = ctx.model_repo.upsert_model_config(tenant_id, payload)
        elif ctx.control_store is not None:
            rec = ctx.control_store.upsert_model_config(tenant_id, payload)
        else:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model configuration repository unavailable."})
        return {"status": "saved", "config": rec}

    # ------------------------------------------------------------------
    # Tool Executions & Human Approval Lifecycle
    # ------------------------------------------------------------------

    @app.get("/api/v1/tools/{tool_execution_id}")
    def get_tool_execution(tool_execution_id: str, auth=Depends(auth_tool_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model persistence unavailable."})
        rec = (
            ctx.model_repo.get_tool_execution_record(principal.tenant_id, tool_execution_id)
            if hasattr(ctx.model_repo, "get_tool_execution_record")
            else ctx.model_repo.get_tool_execution(principal.tenant_id, tool_execution_id)
        )
        if not rec:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_TOOL_NOT_FOUND", "message": "Tool execution not found for tenant."})
        return {"tenant_id": principal.tenant_id, "execution": rec}

    @app.get("/api/v1/approvals")
    def list_approvals(
        status_filter: Optional[str] = Query(default="PENDING_APPROVAL", alias="status"),
        auth=Depends(auth_tool_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not hasattr(ctx.model_repo, "list_tool_executions"):
            return {"tenant_id": principal.tenant_id, "approvals": []}
        records = ctx.model_repo.list_tool_executions(principal.tenant_id, status_filter=status_filter)
        return {"tenant_id": principal.tenant_id, "approvals": records}

    @app.post("/api/v1/tools/{tool_execution_id}/approve")
    def approve_tool(
        tool_execution_id: str,
        body: ToolApprovalRequest,
        auth=Depends(auth_tool_approve),
    ) -> Dict[str, Any]:
        principal, raw_token = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if not ctx.model_repo:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model persistence unavailable."})
        try:
            updated = ctx.model_repo.approve_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=tool_execution_id,
                approval_token=raw_token,
                expected_tool_name=body.expected_tool_name,
                expected_arguments=body.expected_arguments,
            )
            return {"status": "approved", "execution": updated}
        except Exception as exc:
            raise _map_persistence_exception(exc) from exc

    @app.post("/api/v1/tools/{tool_execution_id}/reject")
    def reject_tool(
        tool_execution_id: str,
        body: ToolRejectCancelRequest,
        auth=Depends(auth_tool_reject),
    ) -> Dict[str, Any]:
        principal, raw_token = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if not ctx.model_repo:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model persistence unavailable."})
        try:
            ctx.model_repo.reject_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=tool_execution_id,
                approval_token=raw_token,
                reason=body.reason,
            )
            return {"status": "rejected", "tool_execution_id": tool_execution_id, "tenant_id": tenant_id}
        except Exception as exc:
            raise _map_persistence_exception(exc) from exc

    @app.post("/api/v1/tools/{tool_execution_id}/cancel")
    def cancel_tool(
        tool_execution_id: str,
        body: ToolRejectCancelRequest,
        auth=Depends(auth_any),
    ) -> Dict[str, Any]:
        principal, raw_token = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if not ctx.model_repo:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model persistence unavailable."})
        try:
            ctx.model_repo.cancel_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=tool_execution_id,
                caller_token=raw_token,
                reason=body.reason,
            )
            return {"status": "cancelled", "tool_execution_id": tool_execution_id, "tenant_id": tenant_id}
        except Exception as exc:
            raise _map_persistence_exception(exc) from exc

    @app.post("/api/v1/tools/{tool_execution_id}/execute")
    async def execute_approved_tool(
        tool_execution_id: str,
        auth=Depends(auth_tool_execute),
    ) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo or not ctx.model_manager:
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_RUNTIME_UNCONFIGURED", "message": "ModelManager or persistence unavailable."},
            )
        try:
            return await ctx.model_manager.execute_approved_tool_execution(
                tenant_id=principal.tenant_id,
                tool_execution_id=tool_execution_id,
                continuation_requested_by=principal.principal_id,
                mcp_bridge=ctx.mcp_bridge,
                n8n_bridge=ctx.n8n_bridge,
                strict_mode=ctx.strict_mode,
            )
        except AgentConfigurationError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_AGENT_UNAUTHORIZED", "message": str(exc)}) from exc
        except Exception as exc:
            name = type(exc).__name__
            if name in ("ModelManagerError",):
                msg = str(exc)
                code = "ERR_AGENT_UNAUTHORIZED" if "not authorized" in msg.lower() or "disabled" in msg.lower() or "revoked" in msg.lower() else "ERR_TOOL_CONTINUATION_DENIED"
                status_code = 403 if code == "ERR_AGENT_UNAUTHORIZED" else 409
                raise HTTPException(status_code=status_code, detail={"error_code": code, "message": msg}) from exc
            raise _map_persistence_exception(exc) from exc

    # ------------------------------------------------------------------
    # Tenant Credential Management (Metadata Only; Never Returns Secrets)
    # ------------------------------------------------------------------

    @app.get("/api/v1/credentials/{domain}/{provider}")
    def get_credential_metadata(domain: str, provider: str, auth=Depends(auth_cred_read)) -> Dict[str, Any]:
        principal, _ = auth
        if domain == "model":
            if not ctx.model_repo:
                raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model repository unavailable."})
            if hasattr(ctx.model_repo, "get_tenant_credential_metadata"):
                meta = ctx.model_repo.get_tenant_credential_metadata(principal.tenant_id, provider)
            else:
                exists = ctx.model_repo.get_tenant_credential(principal.tenant_id, provider) is not None
                meta = {"provider": provider, "configured": exists} if exists else None
            if not meta:
                raise HTTPException(status_code=404, detail={"error_code": "ERR_CREDENTIAL_NOT_FOUND", "message": "Credential not found."})
            return {"tenant_id": principal.tenant_id, "domain": domain, "metadata": meta}
        elif domain == "telephony":
            if not ctx.telephony_repo or not hasattr(ctx.telephony_repo, "get_telephony_credential_metadata"):
                raise HTTPException(status_code=503, detail={"error_code": "ERR_TELEPHONY_REPO_UNCONFIGURED", "message": "Telephony credential metadata unavailable."})
            meta = ctx.telephony_repo.get_telephony_credential_metadata(principal.tenant_id, provider)
            if not meta:
                raise HTTPException(status_code=404, detail={"error_code": "ERR_CREDENTIAL_NOT_FOUND", "message": "Telephony credential not found."})
            return {"tenant_id": principal.tenant_id, "domain": domain, "metadata": meta}
        raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_DOMAIN", "message": "Domain must be 'model' or 'telephony'."})

    @app.put("/api/v1/credentials/{domain}/{provider}")
    def put_credential(domain: str, provider: str, body: CredentialUpsertRequest, auth=Depends(auth_cred_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        if domain == "model":
            if not ctx.model_repo:
                raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model repository unavailable."})
            ctx.model_repo.store_tenant_credential(tenant_id, provider, body.secret_value)
            return {"status": "stored", "tenant_id": tenant_id, "domain": domain, "provider": provider}
        elif domain == "telephony":
            if not ctx.telephony_repo or not hasattr(ctx.telephony_repo, "store_telephony_credential"):
                raise HTTPException(status_code=503, detail={"error_code": "ERR_TELEPHONY_REPO_UNCONFIGURED", "message": "Telephony credential storage unavailable."})
            if not body.account_sid or not body.caller_id:
                raise HTTPException(status_code=400, detail={"error_code": "ERR_MISSING_CARRIER_FIELDS", "message": "account_sid and caller_id are required for telephony credentials."})
            ctx.telephony_repo.store_telephony_credential(
                tenant_id=tenant_id,
                carrier=provider,
                account_sid=body.account_sid,
                auth_token=body.secret_value,
                api_key=body.api_key_secret,
                caller_id=body.caller_id,
            )
            return {"status": "stored", "tenant_id": tenant_id, "domain": domain, "provider": provider}
        raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_DOMAIN", "message": "Domain must be 'model' or 'telephony'."})

    @app.delete("/api/v1/credentials/{domain}/{provider}")
    def delete_credential(domain: str, provider: str, auth=Depends(auth_cred_write)) -> Dict[str, Any]:
        principal, _ = auth
        if domain == "model":
            if not ctx.model_repo:
                raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model repository unavailable."})
            if hasattr(ctx.model_repo, "delete_tenant_credential"):
                ctx.model_repo.delete_tenant_credential(principal.tenant_id, provider)
            else:
                ctx.model_repo.revoke_tenant_keys(principal.tenant_id)
            return {"status": "revoked", "tenant_id": principal.tenant_id, "domain": domain, "provider": provider}
        elif domain == "telephony":
            if not ctx.telephony_repo or not hasattr(ctx.telephony_repo, "revoke_telephony_credential"):
                raise HTTPException(status_code=503, detail={"error_code": "ERR_TELEPHONY_REPO_UNCONFIGURED", "message": "Telephony revocation unavailable."})
            ctx.telephony_repo.revoke_telephony_credential(principal.tenant_id, provider)
            return {"status": "revoked", "tenant_id": principal.tenant_id, "domain": domain, "provider": provider}
        raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_DOMAIN", "message": "Domain must be 'model' or 'telephony'."})

    # ------------------------------------------------------------------
    # Voice Sessions, Call Records & Usage Ledger
    # ------------------------------------------------------------------

    @app.get("/api/v1/voice/sessions")
    def list_voice_sessions(auth=Depends(auth_voice_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.telephony_repo or not hasattr(ctx.telephony_repo, "list_call_sessions"):
            return {"tenant_id": principal.tenant_id, "sessions": []}
        return {"tenant_id": principal.tenant_id, "sessions": ctx.telephony_repo.list_call_sessions(principal.tenant_id)}

    @app.get("/api/v1/voice/sessions/{call_sid}")
    def get_voice_session(call_sid: str, auth=Depends(auth_voice_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.telephony_repo:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_TELEPHONY_REPO_UNCONFIGURED", "message": "Telephony repository unavailable."})
        session = ctx.telephony_repo.get_call_session(principal.tenant_id, call_sid)
        if not session:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_SESSION_NOT_FOUND", "message": "Voice session not found for tenant."})
        return {"tenant_id": principal.tenant_id, "session": session.__dict__}

    @app.get("/api/v1/calls")
    def list_calls(auth=Depends(auth_voice_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.telephony_repo or not hasattr(ctx.telephony_repo, "list_call_sessions"):
            return {"tenant_id": principal.tenant_id, "calls": []}
        return {"tenant_id": principal.tenant_id, "calls": ctx.telephony_repo.list_call_sessions(principal.tenant_id)}

    @app.get("/api/v1/usage")
    def get_usage(auth=Depends(auth_usage_read)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model repository unavailable."})
        return {"tenant_id": principal.tenant_id, "usage": ctx.model_repo.query_tenant_usage(principal.tenant_id)}

    @app.get("/api/v1/media/capabilities")
    def get_media_capabilities(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        worker_attached = getattr(app.state, "media_worker_executor", None) is not None
        return {
            "tenant_id": principal.tenant_id,
            "isolated_worker_attached": worker_attached,
            **probe_media_capabilities(),
        }

    @app.get("/api/v1/media/jobs")
    def list_media_jobs(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        jobs = app.state.media_coordinator.list_jobs(tenant_id=principal.tenant_id)
        return {
            "tenant_id": principal.tenant_id,
            "jobs": [
                {
                    "job_id": j.job_id,
                    "capability": j.capability.value,
                    "title": j.title,
                    "agent_id": j.agent_id,
                    "status": j.status.value,
                    "requires_approval": j.requires_approval,
                    "approved": j.approved,
                    "output_asset_id": j.output_asset_id,
                    "actual_cost_usd": j.actual_cost_usd,
                    "retry_eligible": bool(j.status.value == "FAILED" and j.retry_count < j.max_retries),
                    "error": j.error,
                    "created_at": j.created_at,
                }
                for j in jobs
            ],
        }

    @app.post("/api/v1/media/jobs")
    def submit_media_job(body: MediaJobSubmitRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        try:
            spec = app.state.media_coordinator.submit_job(
                tenant_id=tenant_id,
                capability=body.capability,
                title=body.title,
                prompt_or_script=body.prompt_or_script,
                agent_id=body.agent_id,
                params=body.params,
                idempotency_key=body.idempotency_key,
                estimated_cost_usd=body.estimated_cost_usd,
                approved=body.approved,
            )
        except MediaExecutionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_STATE_CONFLICT", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_MEDIA_JOB", "message": str(exc)}) from exc
        return {
            "job": {
                "job_id": spec.job_id,
                "tenant_id": spec.tenant_id,
                "capability": spec.capability.value,
                "title": spec.title,
                "status": spec.status.value,
                "requires_approval": spec.requires_approval,
                "approved": spec.approved,
                "idempotency_key": spec.idempotency_key,
            }
        }

    @app.post("/api/v1/media/jobs/{job_id}/approve")
    def approve_media_job(job_id: str, auth=Depends(auth_tool_approve)) -> Dict[str, Any]:
        principal, _ = auth
        try:
            spec = app.state.media_coordinator.approve_job(tenant_id=principal.tenant_id, job_id=job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_JOB_NOT_FOUND", "message": str(exc)}) from exc
        except MediaExecutionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_STATE_CONFLICT", "message": str(exc)}) from exc
        return {"job": {"job_id": spec.job_id, "status": spec.status.value, "approved": spec.approved}}

    @app.post("/api/v1/media/jobs/{job_id}/cancel")
    def cancel_media_job(job_id: str, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        try:
            spec = app.state.media_coordinator.cancel_job(tenant_id=principal.tenant_id, job_id=job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_JOB_NOT_FOUND", "message": str(exc)}) from exc
        except MediaExecutionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_STATE_CONFLICT", "message": str(exc)}) from exc
        return {"job": {"job_id": spec.job_id, "status": spec.status.value}}

    @app.post("/api/v1/media/jobs/{job_id}/execute")
    async def execute_media_job(job_id: str, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        worker = getattr(app.state, "media_worker_executor", None)
        if worker is None:
            raise HTTPException(
                status_code=503,
                detail={"error_code": "ERR_MEDIA_WORKER_UNAVAILABLE", "message": "No isolated media worker is configured."},
            )
        try:
            spec = await app.state.media_coordinator.execute_job(
                tenant_id=principal.tenant_id,
                job_id=job_id,
                worker=worker,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_JOB_NOT_FOUND", "message": str(exc)}) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_APPROVAL_REQUIRED", "message": str(exc)}) from exc
        except MediaExecutionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_STATE_CONFLICT", "message": str(exc)}) from exc
        return {
            "job": {
                "job_id": spec.job_id,
                "status": spec.status.value,
                "output_asset_id": spec.output_asset_id,
                "actual_cost_usd": spec.actual_cost_usd,
                "error": spec.error,
            }
        }

    @app.get("/api/v1/media/assets")
    def list_media_assets(
        query: str = "",
        project_id: Optional[str] = None,
        capability: Optional[str] = None,
        auth=Depends(auth_agent_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        assets = app.state.media_coordinator.search_assets(
            tenant_id=principal.tenant_id,
            query=query,
            project_id=project_id,
            capability=capability,
        )
        return {
            "tenant_id": principal.tenant_id,
            "assets": [
                {
                    "asset_id": a.asset_id,
                    "job_id": a.job_id,
                    "project_id": a.project_id,
                    "capability": a.capability.value,
                    "filename": a.filename,
                    "mime_type": a.mime_type,
                    "size_bytes": a.size_bytes,
                    "metadata": a.metadata,
                    "status": a.status,
                    "created_at": a.created_at,
                }
                for a in assets
            ],
        }

    @app.get("/api/v1/media/assets/{asset_id}")
    def get_media_asset(asset_id: str, auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        a = app.state.media_coordinator.get_asset(tenant_id=principal.tenant_id, asset_id=asset_id)
        if a is None:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_ASSET_NOT_FOUND", "message": "Media asset not found for tenant."})
        return {
            "asset": {
                "asset_id": a.asset_id,
                "job_id": a.job_id,
                "project_id": a.project_id,
                "capability": a.capability.value,
                "filename": a.filename,
                "mime_type": a.mime_type,
                "size_bytes": a.size_bytes,
                "metadata": a.metadata,
                "status": a.status,
                "created_at": a.created_at,
            }
        }

    @app.get("/api/v1/media/worker/status")
    def get_media_worker_status(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        worker = getattr(app.state, "media_worker", None)
        if worker is None:
            return {"tenant_id": principal.tenant_id, "available": False, "reason": "No isolated media worker attached."}
        return {"tenant_id": principal.tenant_id, **worker.status_snapshot()}

    @app.get("/api/v1/media/projects")
    def list_media_projects(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        projects = app.state.media_coordinator.list_projects(tenant_id=principal.tenant_id)
        return {
            "tenant_id": principal.tenant_id,
            "projects": [
                {
                    "project_id": p.project_id,
                    "title": p.title,
                    "workflow_type": p.workflow_type,
                    "scene_count": len(p.scenes),
                    "total_duration_sec": sum(s.duration_sec for s in p.scenes),
                    "status": p.status,
                    "render_job_id": p.render_job_id,
                }
                for p in projects
            ],
        }

    @app.post("/api/v1/media/projects")
    def create_media_project(body: MediaProjectCreateRequest, auth=Depends(auth_agent_write)) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        try:
            proj = app.state.media_coordinator.create_project(
                tenant_id=tenant_id,
                title=body.title,
                script_text=body.script_text,
                workflow_type=body.workflow_type,
                scene_assets=body.scene_assets,
                scene_durations=body.scene_durations,
                voiceover_path=body.voiceover_path,
                background_audio_path=body.background_audio_path,
                output_filename=body.output_filename,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_MEDIA_PROJECT", "message": str(exc)}) from exc
        return {
            "project": {
                "project_id": proj.project_id,
                "tenant_id": proj.tenant_id,
                "title": proj.title,
                "workflow_type": proj.workflow_type,
                "scenes": [
                    {
                        "scene_id": s.scene_id,
                        "duration_sec": s.duration_sec,
                        "visual_asset_path": s.visual_asset_path,
                        "caption_text": s.caption_text,
                    }
                    for s in proj.scenes
                ],
                "status": proj.status,
            }
        }

    @app.patch("/api/v1/media/projects/{project_id}")
    def update_media_project(
        project_id: str,
        body: MediaProjectUpdateRequest,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        tenant_id = enforce_tenant_match(principal, body.tenant_id)
        try:
            proj = app.state.media_coordinator.update_project(
                tenant_id=tenant_id,
                project_id=project_id,
                title=body.title,
                scenes=body.scenes,
                voiceover_path=body.voiceover_path,
                background_audio_path=body.background_audio_path,
                expected_version=body.expected_version,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_PROJECT_NOT_FOUND", "message": str(exc)}) from exc
        except MediaExecutionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_PROJECT_CONFLICT", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_INVALID_MEDIA_PROJECT", "message": str(exc)}) from exc
        return {
            "project": {
                "project_id": proj.project_id,
                "title": proj.title,
                "version": proj.version,
                "status": proj.status,
                "scenes": [
                    {
                        "scene_id": s.scene_id,
                        "duration_sec": s.duration_sec,
                        "visual_asset_path": s.visual_asset_path,
                        "caption_text": s.caption_text,
                    }
                    for s in proj.scenes
                ],
            }
        }

    @app.post("/api/v1/media/projects/{project_id}/estimate")
    def estimate_media_project_cost(
        project_id: str,
        body: Optional[MediaProjectPrepareAssetsRequest] = None,
        auth=Depends(auth_agent_read),
    ) -> Dict[str, Any]:
        principal, _ = auth
        req = body or MediaProjectPrepareAssetsRequest()
        try:
            return app.state.media_coordinator.estimate_project_cost(
                tenant_id=principal.tenant_id,
                project_id=project_id,
                visual_kind=req.visual_kind,
                visual_provider_id=req.visual_provider_id,
                generate_voiceover=req.generate_voiceover,
                audio_provider_id=req.audio_provider_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_PROJECT_NOT_FOUND", "message": str(exc)}) from exc

    @app.get("/api/v1/media/providers")
    def list_media_providers(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        return {
            "tenant_id": principal.tenant_id,
            "providers": app.state.media_provider_router.list_status(tenant_id=principal.tenant_id),
        }

    @app.post("/api/v1/media/projects/{project_id}/prepare-assets")
    async def prepare_media_project_assets(
        project_id: str,
        body: Optional[MediaProjectPrepareAssetsRequest] = None,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        req = body or MediaProjectPrepareAssetsRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        try:
            proj = await app.state.media_coordinator.prepare_project_assets(
                tenant_id=tenant_id,
                project_id=project_id,
                visual_kind=req.visual_kind,
                visual_provider_id=req.visual_provider_id,
                generate_voiceover=req.generate_voiceover,
                audio_provider_id=req.audio_provider_id,
                voice=req.voice,
                language=req.language,
                max_cost_usd=req.max_cost_usd,
                approved=req.approved,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_PROJECT_NOT_FOUND", "message": str(exc)}) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_APPROVAL_REQUIRED", "message": str(exc)}) from exc
        except MediaProviderRateLimitError as exc:
            raise HTTPException(status_code=429, detail={"error_code": "ERR_MEDIA_RATE_LIMITED", "message": str(exc)}) from exc
        except MediaProviderCostLimitError as exc:
            raise HTTPException(status_code=402, detail={"error_code": "ERR_MEDIA_COST_LIMIT", "message": str(exc)}) from exc
        except MediaProviderSecurityError as exc:
            raise HTTPException(status_code=403, detail={"error_code": "ERR_MEDIA_PROVIDER_SECURITY", "message": str(exc)}) from exc
        except (MediaProviderError, MediaExecutionError) as exc:
            raise HTTPException(status_code=400, detail={"error_code": "ERR_MEDIA_PROVIDER_FAILED", "message": str(exc)}) from exc
        return {
            "project": {
                "project_id": proj.project_id,
                "status": proj.status,
                "voiceover_path": proj.voiceover_path,
                "scenes": [
                    {"scene_id": s.scene_id, "visual_asset_path": s.visual_asset_path}
                    for s in proj.scenes
                ],
            }
        }

    @app.post("/api/v1/media/projects/{project_id}/render")
    def submit_media_project_render(
        project_id: str,
        body: Optional[MediaProjectRenderRequest] = None,
        auth=Depends(auth_agent_write),
    ) -> Dict[str, Any]:
        principal, _ = auth
        req = body or MediaProjectRenderRequest()
        tenant_id = enforce_tenant_match(principal, req.tenant_id)
        try:
            job = app.state.media_coordinator.submit_project_render(
                tenant_id=tenant_id,
                project_id=project_id,
                agent_id=req.agent_id,
                idempotency_key=req.idempotency_key,
                approved=req.approved,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error_code": "ERR_MEDIA_PROJECT_NOT_FOUND", "message": str(exc)}) from exc
        except MediaExecutionError as exc:
            raise HTTPException(status_code=409, detail={"error_code": "ERR_MEDIA_STATE_CONFLICT", "message": str(exc)}) from exc
        return {
            "job": {
                "job_id": job.job_id,
                "project_id": project_id,
                "status": job.status.value,
                "requires_approval": job.requires_approval,
                "approved": job.approved,
            }
        }

    @app.get("/api/v1/mcp/servers")
    def list_mcp_servers(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        bridge = ctx.mcp_bridge
        registry = getattr(bridge, "registry", None) if bridge else None
        servers: List[Dict[str, Any]] = []
        if registry is not None:
            raw_tools = getattr(registry, "_tools", {}) or {}
            by_server: Dict[str, List[str]] = {}
            for _k, meta in raw_tools.items():
                t_id = getattr(meta, "tenant_id", None)
                if t_id and t_id != principal.tenant_id:
                    continue
                sid = str(getattr(meta, "server_id", "default"))
                by_server.setdefault(sid, []).append(str(getattr(meta, "name", "")))
            for sid, tool_names in sorted(by_server.items()):
                servers.append({"server_id": sid, "tools": sorted(t for t in tool_names if t)})
        return {
            "tenant_id": principal.tenant_id,
            "bridge_configured": bridge is not None,
            "servers": servers,
        }

    @app.get("/api/v1/n8n/status")
    def get_n8n_status(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        workflows: List[Dict[str, Any]] = []
        if ctx.model_repo and hasattr(ctx.model_repo, "list_agents"):
            for ag in ctx.model_repo.list_agents(principal.tenant_id) or []:
                vc = ag.get("voice_config") if isinstance(ag.get("voice_config"), dict) else {}
                wfs = ag.get("n8n_workflows") or vc.get("n8n_workflows") or []
                if wfs:
                    workflows.append({"agent_id": ag.get("agent_id"), "workflows": list(wfs)})
        return {
            "tenant_id": principal.tenant_id,
            "bridge_configured": ctx.n8n_bridge is not None,
            "pilot_policy": "EXCLUDED_PENDING_LEGAL_REVIEW",
            "agent_workflows": workflows,
        }

    @app.get("/api/v1/ops/summary")
    def get_ops_summary(auth=Depends(auth_agent_read)) -> Dict[str, Any]:
        principal, _ = auth
        perms = set(principal.permissions or ())
        include_usage = "usage:read" in perms or "*" in perms
        include_maintenance = "admin:maintenance" in perms or "*" in perms

        db_connected = False
        if ctx.model_repo and hasattr(ctx.model_repo, "health_check"):
            try:
                db_connected = bool(ctx.model_repo.health_check())
            except Exception:
                db_connected = False

        revocation_ready = False
        if ctx.revocation_store and hasattr(ctx.revocation_store, "health_check"):
            try:
                revocation_ready = bool(ctx.revocation_store.health_check())
            except Exception:
                revocation_ready = False

        kms_ready = False
        if ctx.kms_provider and hasattr(ctx.kms_provider, "health_check"):
            try:
                kms_ready = bool(ctx.kms_provider.health_check())
            except Exception:
                kms_ready = False

        health_block = {
            "control_plane": "healthy" if db_connected else "degraded",
            "database_connected": db_connected,
            "revocation_store_ready": revocation_ready,
            "kms_ready": kms_ready,
            "strict_mode": bool(ctx.strict_mode),
        }

        if not ctx.model_repo or not hasattr(ctx.model_repo, "get_operational_summary") or not db_connected:
            return {
                "tenant_id": principal.tenant_id,
                "health": health_block,
                "agents": {"available": False, "reason": "Database repository unavailable."},
                "sessions": {"available": False, "reason": "Database repository unavailable."},
                "executions": {"available": False, "reason": "Database repository unavailable."},
                "workers": {"available": False, "reason": "Database repository unavailable."},
                "usage": {"available": False, "reason": "Database repository unavailable."},
                "errors": [],
                "onboarding": {"available": False, "warnings": ["Database repository unavailable."]},
                "backup": {
                    "available": False,
                    "last_backup_at": None,
                    "verification_status": "UNAVAILABLE",
                    "last_restore_test_at": None,
                    "warnings": ["Backup and restore verification history is not persisted in PostgreSQL."],
                },
            }

        summary = ctx.model_repo.get_operational_summary(
            principal.tenant_id,
            include_usage=include_usage,
            include_maintenance=include_maintenance,
        )
        summary["health"] = health_block
        return summary

    # ------------------------------------------------------------------
    # Protected Administrative Operations
    # ------------------------------------------------------------------

    @app.post("/api/v1/admin/maintenance/recover-stale")
    def recover_stale(stale_timeout_sec: float = Query(default=60.0, gt=0), auth=Depends(auth_admin_maint)) -> Dict[str, Any]:
        principal, _ = auth
        if not ctx.model_repo:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REPO_UNCONFIGURED", "message": "Model repository unavailable."})
        recovered = ctx.model_repo.recover_stale_executions(stale_timeout_sec=stale_timeout_sec, tenant_id=principal.tenant_id)
        return {"status": "completed", "tenant_id": principal.tenant_id, "recovered_count": len(recovered), "recovered": recovered}

    @app.post("/api/v1/admin/tokens/revoke")
    def revoke_token(body: TokenRevokeRequest, auth=Depends(auth_revoke)) -> Dict[str, Any]:
        principal, _ = auth
        if ctx.revocation_store is None:
            raise HTTPException(status_code=503, detail={"error_code": "ERR_REVOCATION_UNCONFIGURED", "message": "JTI revocation store unavailable."})
        exp = body.expires_at or (time.time() + 3600.0)
        ctx.revocation_store.revoke_jti(body.jti, exp)
        return {"status": "revoked", "jti": body.jti, "revoked_by": principal.principal_id, "tenant_id": principal.tenant_id}

    # ------------------------------------------------------------------
    # Authenticated Carrier Webhooks & Media WebSockets (P0.4)
    # ------------------------------------------------------------------
    app.state.active_streams = {}
    app.state._dev_telephony_repo = None
    if ctx.telephony_repo is None and not ctx.strict_mode:
        from src.telephony.persistence import SqliteTelephonyRepository

        app.state._dev_telephony_repo = SqliteTelephonyRepository(":memory:")

    def _resolve_carrier_edge_ws_url(
        request: Request,
        peer_ip: Optional[str],
        carrier: str,
        call_sid: str,
    ) -> str:
        if ctx.carrier_edge_public_url:
            base = ctx.carrier_edge_public_url.rstrip("/")
        else:
            ext_host = (
                request.headers.get("x-forwarded-host")
                if (peer_ip and ctx.trusted_proxies.is_trusted_peer(peer_ip))
                else None
            )
            host = (ext_host or request.headers.get("host") or "localhost:8080").split(",")[0].strip()
            base = f"wss://{host}"
        return f"{base}/edge/v1/carrier/{quote(carrier, safe='')}/{quote(call_sid, safe='')}"

    async def _handle_twilio_voice(request: Request) -> Response:
        from src.telephony.twilio_adapter import TwilioAdapter

        payload = await _parse_carrier_payload(request)
        route = _resolve_carrier_route(ctx, "twilio", payload)
        tenant_id = str(route["tenant_id"]).strip()
        auth_token = str(route.get("auth_token") or "")
        account_sid = str(route.get("account_sid") or "")
        agent_id = str(route.get("agent_id") or "default-voice-agent")

        external_url = reconstruct_external_url(request, ctx.trusted_proxies)
        peer_ip = extract_client_ip(request)
        headers = {k: v for k, v in request.headers.items()}
        res_repo = ctx.telephony_repo or getattr(app.state, "_dev_telephony_repo", None)
        adapter = TwilioAdapter(
            account_sid=account_sid,
            auth_token=auth_token,
            telephony_repo=res_repo,
        )
        req_ts = headers.get("x-twilio-timestamp") or headers.get("X-Twilio-Timestamp")
        ts_val: Optional[float] = None
        if req_ts is not None:
            try:
                ts_val = float(req_ts)
            except ValueError as exc:
                raise HTTPException(status_code=403, detail={"error_code": "ERR_INVALID_TIMESTAMP"}) from exc

        if not adapter.validate_incoming_webhook(
            url=external_url,
            headers=headers,
            post_data=payload,
            timestamp=ts_val,
            tenant_id=tenant_id,
            client_ip=peer_ip,
            trusted_proxies=list(ctx.trusted_proxies.trusted_cidrs),
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error_code": "ERR_INVALID_CARRIER_SIGNATURE", "message": "Twilio webhook signature or replay validation failed."},
            )

        raw_call_sid = str(payload.get("CallSid") or "").strip()
        if not raw_call_sid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error_code": "ERR_MISSING_CALL_METADATA", "message": "Missing required Twilio CallSid."},
            )
        if res_repo is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"error_code": "ERR_TELEPHONY_REPO_UNAVAILABLE", "message": "Durable telephony repository required."},
            )

        session = adapter.parse_inbound_call(payload, tenant_id=tenant_id, agent_id=agent_id)
        if hasattr(res_repo, "save_call_session"):
            res_repo.save_call_session(session)

        lk_url_env = os.environ.get("LIVEKIT_URL", "").strip()
        lk_key_env = os.environ.get("LIVEKIT_API_KEY", "").strip()
        lk_secret_env = os.environ.get("LIVEKIT_API_SECRET", "").strip()
        livekit_configured = bool(lk_url_env and lk_key_env and lk_secret_env)
        req_takeover_flag = (
            bool(ctx.require_takeover_eviction)
            if ctx.require_takeover_eviction is not None
            else (True if (livekit_configured or ctx.sfu_eviction_coordinator is not None or ctx.livekit_room_admin is not None) else None)
        )

        try:
            prov = provision_inbound_carrier_edge_session(
                res_repo,
                edge_auth_secret=ctx.carrier_edge_auth_secret,
                tenant_id=tenant_id,
                carrier="twilio",
                call_sid=session.call_sid,
                account_sid=account_sid,
                edge_node_id=ctx.carrier_edge_node_id,
                livekit_room=build_livekit_room_name(tenant_id, session.call_sid),
                capability_ttl_sec=ctx.carrier_capability_ttl_sec,
                require_takeover_eviction=req_takeover_flag,
            )
        except InboundProvisionError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error_code": exc.error_code, "message": str(exc)},
            ) from exc

        stream_url = _resolve_carrier_edge_ws_url(request, peer_ip, "twilio", session.call_sid)
        try:
            twiml, media_type = adapter.generate_inbound_response(
                session,
                stream_url=stream_url,
                custom_parameters={"nexus_cap": prov.carrier_capability},
            )
        except Exception as exc:
            prov.rollback(reason=f"TWIML_BUILD_FAILED:{type(exc).__name__}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"error_code": "ERR_CARRIER_RESPONSE_BUILD_FAILED", "message": "Unable to build carrier stream response."},
            ) from exc
        return Response(content=twiml, media_type=media_type)

    async def _handle_twilio_status(request: Request) -> Dict[str, Any]:
        from src.telephony.twilio_adapter import TwilioAdapter

        payload = await _parse_carrier_payload(request)
        route = _resolve_carrier_route(ctx, "twilio", payload)
        tenant_id = str(route["tenant_id"]).strip()
        auth_token = str(route.get("auth_token") or "")
        external_url = reconstruct_external_url(request, ctx.trusted_proxies)
        peer_ip = extract_client_ip(request)
        headers = {k: v for k, v in request.headers.items()}
        adapter = TwilioAdapter(
            account_sid=str(route.get("account_sid") or ""),
            auth_token=auth_token,
            telephony_repo=ctx.telephony_repo,
        )
        if not adapter.validate_incoming_webhook(
            url=external_url,
            headers=headers,
            post_data=payload,
            tenant_id=tenant_id,
            client_ip=peer_ip,
            trusted_proxies=list(ctx.trusted_proxies.trusted_cidrs),
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error_code": "ERR_INVALID_CARRIER_SIGNATURE", "message": "Twilio status webhook rejected."},
            )
        event = adapter.normalize_lifecycle_event(payload, tenant_id=tenant_id)
        if ctx.telephony_repo is not None and hasattr(ctx.telephony_repo, "record_call_event"):
            ctx.telephony_repo.record_call_event(event)
        return {"status": "accepted", "call_sid": event.call_sid, "call_status": event.status.value, "tenant_id": tenant_id}

    async def _handle_exotel_voice(request: Request) -> Response:
        from src.telephony.exotel_adapter import ExotelAdapter

        payload = await _parse_carrier_payload(request)
        route = _resolve_carrier_route(ctx, "exotel", payload)
        tenant_id = str(route["tenant_id"]).strip()
        agent_id = str(route.get("agent_id") or "default-voice-agent")
        headers = {k: v for k, v in request.headers.items()}
        peer_ip = extract_client_ip(request)
        res_repo = ctx.telephony_repo or getattr(app.state, "_dev_telephony_repo", None)
        adapter = ExotelAdapter(
            api_token=str(route.get("auth_token") or route.get("api_token") or ""),
            api_key=str(route.get("api_key") or ""),
            account_sid=str(route.get("account_sid") or ""),
            caller_id=str(route.get("caller_id") or ""),
            telephony_repo=res_repo,
        )
        external_url = reconstruct_external_url(request, ctx.trusted_proxies)
        if not adapter.validate_incoming_webhook(
            url=external_url,
            headers=headers,
            post_data=payload,
            tenant_id=tenant_id,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error_code": "ERR_INVALID_CARRIER_SIGNATURE", "message": "Exotel webhook token or replay validation failed."},
            )
        raw_call_sid = str(payload.get("CallSid") or payload.get("Sid") or "").strip()
        if not raw_call_sid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error_code": "ERR_MISSING_CALL_METADATA", "message": "Missing required Exotel CallSid."},
            )
        session = adapter.parse_inbound_call(payload, tenant_id=tenant_id, agent_id=agent_id)
        if res_repo is not None and hasattr(res_repo, "save_call_session"):
            res_repo.save_call_session(session)

        # Exotel's documented dynamic Voicebot HTTP response (`{"url": "wss://..."}`) only
        # populates `start.custom_parameters` via WS URL query parameters, which are prohibited
        # for capabilities. Fail closed without emitting legacy routes, query capabilities, or
        # undocumented response fields unless explicit non-strict dev compat is enabled.
        if not ctx.legacy_worker_ws_enabled:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail={
                    "error_code": "ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED",
                    "message": (
                        "Exotel AgentStream dynamic HTTP webhook cannot deliver one-time `nexus_cap` "
                        "into `start.custom_parameters` without prohibited URL query parameters."
                    ),
                },
            )

        ext_host = request.headers.get("x-forwarded-host") if (peer_ip and ctx.trusted_proxies.is_trusted_peer(peer_ip)) else None
        host = (ext_host or request.headers.get("host") or "localhost:8080").split(",")[0].strip()
        stream_url = f"wss://{host}/ws/streams/exotel/{session.call_sid}"
        body_json, media_type = adapter.generate_inbound_response(session, stream_url=stream_url)
        return Response(content=body_json, media_type=media_type)

    async def _handle_exotel_status(request: Request) -> Dict[str, Any]:
        from src.telephony.exotel_adapter import ExotelAdapter

        payload = await _parse_carrier_payload(request)
        route = _resolve_carrier_route(ctx, "exotel", payload)
        tenant_id = str(route["tenant_id"]).strip()
        headers = {k: v for k, v in request.headers.items()}
        adapter = ExotelAdapter(
            api_token=str(route.get("auth_token") or route.get("api_token") or ""),
            api_key=str(route.get("api_key") or ""),
            account_sid=str(route.get("account_sid") or ""),
            telephony_repo=ctx.telephony_repo,
        )
        external_url = reconstruct_external_url(request, ctx.trusted_proxies)
        if not adapter.validate_incoming_webhook(
            url=external_url,
            headers=headers,
            post_data=payload,
            tenant_id=tenant_id,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error_code": "ERR_INVALID_CARRIER_SIGNATURE", "message": "Exotel status callback rejected."},
            )
        event = adapter.normalize_lifecycle_event(payload, tenant_id=tenant_id)
        if ctx.telephony_repo is not None and hasattr(ctx.telephony_repo, "record_call_event"):
            ctx.telephony_repo.record_call_event(event)
        return {"status": "accepted", "call_sid": event.call_sid, "call_status": event.status.value, "tenant_id": tenant_id}

    app.add_api_route("/webhooks/twilio/voice", _handle_twilio_voice, methods=["POST"])
    app.add_api_route("/api/v1/telephony/twilio/incoming", _handle_twilio_voice, methods=["POST"])
    app.add_api_route("/webhooks/twilio/status", _handle_twilio_status, methods=["POST"])
    app.add_api_route("/api/v1/telephony/twilio/callback", _handle_twilio_status, methods=["POST"])
    app.add_api_route("/webhooks/exotel/voice", _handle_exotel_voice, methods=["POST"])
    app.add_api_route("/api/v1/telephony/exotel/incoming", _handle_exotel_voice, methods=["POST"])
    app.add_api_route("/webhooks/exotel/status", _handle_exotel_status, methods=["POST"])
    app.add_api_route("/api/v1/telephony/exotel/callback", _handle_exotel_status, methods=["POST"])

    def _extract_ws_stream_token(websocket: WebSocket, query_token: Optional[str]) -> Optional[str]:
        # Prefer explicit header transport when client supports it; fall back to query param for Twilio/Exotel callbacks.
        auth_hdr = (websocket.headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            hdr_tok = auth_hdr[7:].strip()
            if hdr_tok:
                return hdr_tok
        x_tok = (websocket.headers.get("x-stream-token") or "").strip()
        if x_tok:
            return x_tok
        return (query_token or "").strip() or None

    async def _handle_carrier_media_ws(websocket: WebSocket, carrier: str, call_sid: str, token: Optional[str]) -> None:
        if not ctx.legacy_worker_ws_enabled:
            await websocket.close(code=1008, reason=ctx.legacy_worker_ws_policy_reason)
            return
        raw_token = _extract_ws_stream_token(websocket, token)
        verified = _verify_stream_token(ctx.stream_token_secret, raw_token, carrier, call_sid)
        if not verified:
            await websocket.close(code=1008, reason="Unauthorized stream token")
            return
        tenant_id, token_nonce, token_exp = verified

        # Authoritative durable repository for one-time token consumption and atomic call reservation.
        # In strict mode, missing durable repository fails closed (never falls back to process memory).
        res_repo = ctx.telephony_repo
        if res_repo is None or not hasattr(res_repo, "acquire_stream_reservation"):
            if ctx.strict_mode:
                await websocket.close(code=1008, reason="Durable reservation repository required")
                return
            res_repo = app.state._dev_telephony_repo
            if res_repo is None:
                await websocket.close(code=1008, reason="Reservation repository unavailable")
                return

        resolved_agent_id = "voice-stream"
        if ctx.telephony_repo is not None and hasattr(ctx.telephony_repo, "get_call_session"):
            existing_call = ctx.telephony_repo.get_call_session(tenant_id, call_sid)
            if existing_call is not None:
                if existing_call.tenant_id != tenant_id or existing_call.call_sid != call_sid:
                    await websocket.close(code=1008, reason="Tenant/session mismatch")
                    return
                resolved_agent_id = existing_call.agent_id or resolved_agent_id

        # Step 3: Atomically consume one-time stream token nonce BEFORE acquiring reservation or accepting WS.
        consumed_ok, consume_err = res_repo.consume_stream_token(
            tenant_id=tenant_id,
            token_nonce=token_nonce,
            carrier=carrier,
            call_sid=call_sid,
            expires_at=float(token_exp),
        )
        if not consumed_ok:
            await websocket.close(code=1008, reason="Stream token rejected or already consumed")
            return

        # Step 4: Atomically acquire durable exclusive reservation keyed by (tenant_id, carrier, call_sid).
        # Reconciliation policy: if reservation fails after token consumption, the nonce stays consumed;
        # the caller must mint a fresh stream token (e.g. new webhook/control-plane handoff) once active
        # session ends or lease expires.
        lk_url_env = os.environ.get("LIVEKIT_URL", "").strip()
        lk_key_env = os.environ.get("LIVEKIT_API_KEY", "").strip()
        lk_secret_env = os.environ.get("LIVEKIT_API_SECRET", "").strip()
        livekit_configured = bool(lk_url_env and lk_key_env and lk_secret_env)
        target_lk_room = build_livekit_room_name(tenant_id, call_sid)
        req_takeover_flag = (
            bool(ctx.require_takeover_eviction)
            if ctx.require_takeover_eviction is not None
            else (True if (livekit_configured or ctx.sfu_eviction_coordinator is not None or ctx.livekit_room_admin is not None) else None)
        )
        reserved_ok, reservation, res_err = res_repo.acquire_stream_reservation(
            tenant_id=tenant_id,
            carrier=carrier,
            call_sid=call_sid,
            ttl_sec=60.0,
            livekit_room=target_lk_room,
            require_takeover_eviction=req_takeover_flag,
        )
        if not reserved_ok or reservation is None:
            logger.warning(
                "Carrier stream reservation rejected (%s, %s, %s): %s. Consumed token not restored.",
                carrier,
                tenant_id,
                call_sid,
                scrub_sensitive_string(str(res_err or "CONFLICT")),
            )
            await websocket.close(code=1008, reason="Carrier stream reservation conflict or unavailable")
            return

        owner_id = reservation.owner_id
        fencing_generation = getattr(reservation, "fencing_generation", 1)
        participant_identity = getattr(reservation, "participant_identity", None) or build_livekit_participant_identity(
            tenant_id, carrier, call_sid, owner_id, int(fencing_generation)
        )
        effective_lk_room = getattr(reservation, "livekit_room", None) or target_lk_room
        stream_key = f"{carrier}:{tenant_id}:{call_sid}"
        runner: Optional[CarrierMediaSessionRunner] = None
        ws_accepted = False
        released_once = False
        import anyio

        def _release_lease_owner_checked() -> bool:
            nonlocal released_once
            if released_once:
                return True
            released_once = True
            return res_repo.release_stream_reservation(
                tenant_id=tenant_id,
                carrier=carrier,
                call_sid=call_sid,
                owner_id=owner_id,
                expected_generation=fencing_generation,
            )

        try:
            # Step 5: Resolve & authorize tenant-scoped agent configuration (no silent default fallback).
            resolved_model_id: Optional[str] = None
            resolved_cred_mode: Optional[str] = None
            resolved_prompt: Optional[str] = None
            resolved_voice_cfg: Dict[str, Any] = {}
            require_agent_cfg = ctx.strict_mode or (
                ctx.model_repo is not None and hasattr(ctx.model_repo, "get_agent")
            )
            if require_agent_cfg:
                agent_cfg = resolve_authorized_agent_config(
                    tenant_id=tenant_id,
                    agent_id=resolved_agent_id,
                    model_repo=ctx.model_repo,
                    model_manager=ctx.model_manager,
                    strict_mode=ctx.strict_mode,
                )
                resolved_model_id = agent_cfg.model_id
                resolved_cred_mode = agent_cfg.credential_mode
                resolved_prompt = agent_cfg.system_prompt
                resolved_voice_cfg = agent_cfg.voice_config

            stt_engine = ctx.stt_factory() if ctx.stt_factory is not None else None
            tts_engine = ctx.tts_factory() if ctx.tts_factory is not None else None

            async def _ws_send(payload: str) -> None:
                await websocket.send_text(payload)

            def _renew_lease() -> bool:
                ok_renew, _, _ = res_repo.renew_stream_reservation(
                    tenant_id=tenant_id,
                    carrier=carrier,
                    call_sid=call_sid,
                    owner_id=owner_id,
                    ttl_sec=60.0,
                    expected_generation=fencing_generation,
                )
                return ok_renew

            def _validate_generation(expected_gen: int) -> bool:
                try:
                    validator = getattr(res_repo, "validate_stream_ownership", None)
                    if not callable(validator):
                        return False
                    ok_valid, _, _ = validator(
                        tenant_id=tenant_id,
                        carrier=carrier,
                        call_sid=call_sid,
                        owner_id=owner_id,
                        expected_generation=expected_gen,
                        require_eviction_confirmed=True,
                    )
                    return bool(ok_valid)
                except Exception as exc:
                    logger.warning(
                        "Stream generation validation failed closed (%s, %s, %s): %s",
                        carrier,
                        tenant_id,
                        call_sid,
                        scrub_sensitive_string(type(exc).__name__),
                    )
                    return False

            eviction_coord = ctx.sfu_eviction_coordinator
            if eviction_coord is None and ctx.livekit_room_admin is not None:
                eviction_coord = SfuEvictionCoordinator(repo=res_repo, room_admin=ctx.livekit_room_admin)
            elif eviction_coord is None and livekit_configured:
                eviction_coord = SfuEvictionCoordinator.from_env(
                    repo=res_repo,
                    livekit_url=lk_url_env,
                    api_key=lk_key_env,
                    api_secret=lk_secret_env,
                )

            takeover_pending = getattr(reservation, "takeover_state", TakeoverState.ACTIVE_NEW.value) != TakeoverState.ACTIVE_NEW.value
            if takeover_pending and eviction_coord is None and ctx.strict_mode:
                raise ConfigurationError(
                    "Takeover reservation requires SfuEvictionCoordinator in strict mode (failing closed)."
                )

            worker_lk_url: Optional[str] = None
            worker_lk_token: Optional[str] = None
            if livekit_configured:
                worker_lk_url = lk_url_env
                worker_lk_token = mint_worker_livekit_jwt(
                    api_key=lk_key_env,
                    api_secret=lk_secret_env,
                    room=effective_lk_room,
                    participant_identity=participant_identity,
                    ttl_seconds=120,
                    participant_name=f"Nexus-{resolved_agent_id[:24]}",
                )

            runner = CarrierMediaSessionRunner(
                carrier=carrier,
                tenant_id=tenant_id,
                agent_id=resolved_agent_id,
                call_sid=call_sid,
                websocket_sender=_ws_send,
                model_manager=ctx.model_manager,
                model_id=resolved_model_id,
                credential_mode=resolved_cred_mode,
                telephony_repo=ctx.telephony_repo,
                stt=stt_engine,
                tts=tts_engine,
                strict_mode=ctx.strict_mode,
                system_prompt=resolved_prompt,
                voice_config=resolved_voice_cfg,
                require_agent_config=require_agent_cfg,
                livekit_room_url=worker_lk_url,
                livekit_room_token=worker_lk_token,
                reservation_owner_id=owner_id,
                fencing_generation=fencing_generation,
                expected_generation_validator=_validate_generation,
                reservation_renewer=_renew_lease,
                reservation_releaser=_release_lease_owner_checked,
                participant_identity=participant_identity,
                livekit_room_name=effective_lk_room,
                sfu_eviction_coordinator=eviction_coord,
                require_distributed_takeover_safety=(
                    ctx.strict_mode and (livekit_configured or eviction_coord is not None or takeover_pending)
                ),
            )

            # Step 6: Accept WebSocket AFTER reservation acquisition, eviction confirmation, and runner configuration,
            # BEFORE runner.start() plays outbound disclosure audio over the WebSocket.
            await websocket.accept()
            ws_accepted = True
            app.state.active_streams[stream_key] = {
                "tenant_id": tenant_id,
                "agent_id": resolved_agent_id,
                "carrier": carrier,
                "call_sid": call_sid,
                "reservation_id": reservation.reservation_id,
                "owner_id": owner_id,
                "fencing_generation": fencing_generation,
                "participant_identity": participant_identity,
                "livekit_room": effective_lk_room,
                "runner": runner,
                "bridge": runner.bridge,
                "handler": runner.handler,
            }
            try:
                await runner.start()
            except Exception:
                try:
                    await websocket.close(code=1011, reason="Media session startup failure")
                except Exception:
                    pass
                raise

            closure_task = asyncio.create_task(runner.wait_for_closure(), name=f"ws-close-watch-{call_sid}")
            try:
                while not runner.is_closed and not runner.lease_lost:
                    recv_task = asyncio.create_task(websocket.receive_text(), name=f"ws-recv-{call_sid}")
                    done, _ = await asyncio.wait(
                        {recv_task, closure_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if closure_task in done or runner.is_closed or runner.lease_lost:
                        if not recv_task.done():
                            recv_task.cancel()
                            try:
                                await recv_task
                            except (asyncio.CancelledError, WebSocketDisconnect, Exception):
                                pass
                        try:
                            await websocket.close(code=1008, reason=runner.close_reason or "RESERVATION_LEASE_LOST")
                        except Exception:
                            pass
                        break
                    raw_msg = recv_task.result()
                    res = await runner.handle_ws_message(raw_msg)
                    if runner.is_closed or runner.lease_lost or res.get("event") == "closed":
                        try:
                            await websocket.close(code=1008, reason=runner.close_reason or "RESERVATION_LEASE_LOST")
                        except Exception:
                            pass
                        break
                    await runner.drain_queues(timeout_sec=0.25)
                    if runner.is_closed or runner.lease_lost:
                        try:
                            await websocket.close(code=1008, reason=runner.close_reason or "RESERVATION_LEASE_LOST")
                        except Exception:
                            pass
                        break
                    ack_res = await runner.send_control_payload(
                        json.dumps({"ack": res.get("status", "ok"), "event": res.get("event"), "error": res.get("error")})
                    )
                    if not ack_res.completed or runner.is_closed or runner.lease_lost:
                        try:
                            await websocket.close(
                                code=1008,
                                reason=ack_res.reason or runner.close_reason or "RESERVATION_LEASE_LOST",
                            )
                        except Exception:
                            pass
                        break
                    if res.get("event") == "stop":
                        break
            finally:
                if not closure_task.done():
                    closure_task.cancel()
                    try:
                        await closure_task
                    except asyncio.CancelledError:
                        pass
        except (WebSocketDisconnect, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError) and not ws_accepted:
                raise
        except (ConfigurationError, AgentConfigurationError) as exc:
            logger.warning(
                "Carrier media startup rejected (%s, %s, %s): %s",
                carrier,
                tenant_id,
                call_sid,
                scrub_sensitive_string(str(exc)),
            )
            if not ws_accepted:
                try:
                    await websocket.close(code=1008, reason="Unauthorized or invalid carrier session configuration")
                except Exception:
                    pass
        except Exception as exc:
            logger.error(
                "Carrier media session failed (%s, %s, %s): %s",
                carrier,
                tenant_id,
                call_sid,
                scrub_sensitive_string(f"{type(exc).__name__}: {exc}"),
            )
            if not ws_accepted:
                try:
                    await websocket.close(code=1011, reason="Media session startup failure")
                except Exception:
                    pass
        finally:
            app.state.active_streams.pop(stream_key, None)
            with anyio.CancelScope(shield=True):
                try:
                    if runner is not None:
                        await runner.close(shielded=True, cleanup_timeout_sec=2.0)
                finally:
                    if not released_once:
                        try:
                            await asyncio.wait_for(asyncio.to_thread(_release_lease_owner_checked), timeout=2.0)
                        except Exception:
                            pass

    if ctx.legacy_worker_ws_enabled:
        @app.websocket("/ws/streams/twilio/{call_sid}")
        async def twilio_media_stream_ws(websocket: WebSocket, call_sid: str, token: Optional[str] = Query(default=None)):
            await _handle_carrier_media_ws(websocket, "twilio", call_sid, token)

        @app.websocket("/ws/streams/exotel/{call_sid}")
        async def exotel_media_stream_ws(websocket: WebSocket, call_sid: str, token: Optional[str] = Query(default=None)):
            await _handle_carrier_media_ws(websocket, "exotel", call_sid, token)

    # ------------------------------------------------------------------
    # Explicitly Disabled Dev Simulation (Auth-Protected Only in Dev Profile)
    # ------------------------------------------------------------------

    dev_sim_enabled = enable_dev_simulation if enable_dev_simulation is not None else (
        os.environ.get("NEXUS_ENV", "").strip().lower() == "development"
        and os.environ.get("NEXUS_ENABLE_DEV_SIMULATION", "").strip().lower() == "true"
    )
    if dev_sim_enabled:
        @app.post("/api/simulate_turn")
        def simulate_turn(body: DevSimulateTurnRequest, auth=Depends(auth_any)) -> Dict[str, Any]:
            principal, _ = auth
            enforce_tenant_match(principal, body.tenant_id)
            redacted_text, pii_detected = VoiceSecurityValidator.redact_pii(body.utterance)
            return {
                "status": "success",
                "tenant_id": principal.tenant_id,
                "redacted_utterance": redacted_text,
                "pii_detected": pii_detected,
                "reply": f"Nexus Assistant (dev simulation) received: '{redacted_text}'.",
            }

    # ------------------------------------------------------------------
    # Static UI (Optional Local Demo UI; never intercepts /api/* or /metrics)
    # ------------------------------------------------------------------

    if mount_static_ui and STATIC_DIR.exists():
        @app.get("/", include_in_schema=False)
        def serve_index() -> Response:
            index = STATIC_DIR / "index.html"
            if not index.exists():
                raise HTTPException(status_code=404, detail="Not Found")
            return FileResponse(index, media_type="text/html")

        @app.get("/agents", include_in_schema=False)
        def serve_agents_dashboard() -> Response:
            agents_page = STATIC_DIR / "agents.html"
            if not agents_page.exists():
                raise HTTPException(status_code=404, detail="Not Found")
            return FileResponse(agents_page, media_type="text/html")

        @app.get("/chat", include_in_schema=False)
        def serve_chat_ui() -> Response:
            chat_page = STATIC_DIR / "chat.html"
            if not chat_page.exists():
                raise HTTPException(status_code=404, detail="Not Found")
            return FileResponse(chat_page, media_type="text/html")

        @app.get("/ops", include_in_schema=False)
        def serve_ops_ui() -> Response:
            ops_page = STATIC_DIR / "ops.html"
            if not ops_page.exists():
                raise HTTPException(status_code=404, detail="Not Found")
            return FileResponse(ops_page, media_type="text/html")

        @app.get("/platform", include_in_schema=False)
        def serve_platform_ui() -> Response:
            platform_page = STATIC_DIR / "platform.html"
            if not platform_page.exists():
                raise HTTPException(status_code=404, detail="Not Found")
            return FileResponse(platform_page, media_type="text/html")

        for asset_name, media_type in (
            ("style.css", "text/css"),
            ("app.js", "application/javascript"),
            ("agents.css", "text/css"),
            ("agents.js", "application/javascript"),
            ("chat.css", "text/css"),
            ("chat.js", "application/javascript"),
            ("ops.css", "text/css"),
            ("ops.js", "application/javascript"),
            ("platform.css", "text/css"),
            ("platform.js", "application/javascript"),
        ):
            asset_path = STATIC_DIR / asset_name
            if asset_path.exists():
                def _make_asset(p: Path, mt: str):
                    def _handler() -> Response:
                        return FileResponse(p, media_type=mt)
                    return _handler
                app.add_api_route(f"/{asset_name}", _make_asset(asset_path, media_type), methods=["GET"], include_in_schema=False)

    return app


def create_metrics_app(metrics_auth_token: Optional[str] = None) -> FastAPI:
    """
    Separate internal-only Prometheus metrics ASGI app bound on port 9090 (DEC-006).
    Never mounted onto the public control-plane ingress app.
    """
    expected = (
        metrics_auth_token
        if metrics_auth_token is not None
        else (os.environ.get("NEXUS_METRICS_AUTH_TOKEN") or "").strip() or None
    )
    metrics_app = FastAPI(title="Nexus Internal Metrics Listener", docs_url=None, redoc_url=None)

    @metrics_app.get("/metrics")
    def export_metrics(request: Request) -> Response:
        verify_internal_metrics_auth(request, expected)
        payload = GLOBAL_METRICS.export_prometheus_text()
        return Response(content=payload, media_type="text/plain; version=0.0.4; charset=utf-8")

    return metrics_app


async def serve_control_plane_and_metrics(
    api_host: str = "127.0.0.1",
    api_port: int = 8080,
    metrics_host: str = "127.0.0.1",
    metrics_port: int = 9090,
) -> None:
    """Runs control-plane API with explicit fail-closed bootstrap and internal :9090 metrics server via Uvicorn."""
    import uvicorn

    deps = bootstrap_control_plane_dependencies()
    api_server = uvicorn.Server(uvicorn.Config(create_control_plane_app(deps=deps), host=api_host, port=api_port, log_level="info"))
    metrics_server = uvicorn.Server(
        uvicorn.Config(create_metrics_app(metrics_auth_token=deps.metrics_auth_token), host=metrics_host, port=metrics_port, log_level="warning")
    )
    await asyncio.gather(api_server.serve(), metrics_server.serve())


if __name__ == "__main__":
    cfg = load_and_validate_runtime_config(role="control_plane")
    asyncio.run(serve_control_plane_and_metrics(cfg.bind_host, cfg.port, cfg.metrics_host, cfg.metrics_port))

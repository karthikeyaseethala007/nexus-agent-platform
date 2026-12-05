"""
Opt-In Live Provider Integration Suite (Disabled by Default).

Set NEXUS_RUN_LIVE_INTEGRATION=1 with valid provider credentials in the environment
to verify real LiveKit SFU, Deepgram STT, Cartesia/ElevenLabs TTS, and OpenRouter LLM connectivity.
"""

from __future__ import annotations

import os
import pytest

_LIVE_ENABLED = os.getenv("NEXUS_RUN_LIVE_INTEGRATION", "").strip() == "1"
pytestmark = pytest.mark.skipif(
    not _LIVE_ENABLED,
    reason="Opt-in live integration suite disabled by default (set NEXUS_RUN_LIVE_INTEGRATION=1 to run).",
)


@pytest.mark.asyncio
async def test_live_deepgram_stt_smoke():
    from src.speech.deepgram_stt import DeepgramSTT
    stt = DeepgramSTT(model=os.getenv("DEEPGRAM_MODEL", "nova-3"))
    await stt.initialize()
    await stt.close()


@pytest.mark.asyncio
async def test_live_cartesia_tts_smoke():
    from src.speech.cartesia_tts import CartesiaTTS
    tts = CartesiaTTS(model_id=os.getenv("CARTESIA_MODEL", "sonic-3"))
    await tts.initialize()
    await tts.close()


@pytest.mark.asyncio
async def test_live_openrouter_chat_smoke():
    from src.core.model_manager import ChatRequest, ExecutionMode, ModelManager
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY, register_default_openrouter=True)
    req = ChatRequest(
        messages=[{"role": "user", "content": "Reply with 'ok'."}],
        model_id=os.getenv("NEXUS_LIVE_TEST_MODEL", "openai/gpt-4o-mini"),
        tenant_id=os.getenv("NEXUS_LIVE_TEST_TENANT", "tenant-live-smoke"),
        credential_mode="CENTRAL",
        max_tokens=16,
    )
    resp = await mm.execute_chat_with_fallback(req)
    assert resp.content

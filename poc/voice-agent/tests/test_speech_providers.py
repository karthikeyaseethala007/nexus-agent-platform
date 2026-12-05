"""Unit tests for Speech Provider abstraction, model selection, and configuration switching."""

import pytest

from src.config import SpeechConfig, VoicePlatformConfig
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramSTT, MissingCredentialsError
from src.speech.elevenlabs_tts import ElevenLabsTTS
from src.speech.mock_speech import MockSTT, MockTTS


def test_speech_config_provider_switching():
    # Test switching providers in configuration
    config = VoicePlatformConfig()
    assert config.speech.stt_provider == "mock"
    assert config.speech.tts_provider == "mock"

    # Switch to Deepgram Nova-3 & Cartesia Sonic-3.6
    config.speech.stt_provider = "deepgram_nova3"
    config.speech.tts_provider = "cartesia_sonic"
    assert config.speech.stt_provider == "deepgram_nova3"
    assert config.speech.tts_provider == "cartesia_sonic"

    # Switch to Deepgram Flux & ElevenLabs Flash
    config.speech.stt_provider = "deepgram_flux"
    config.speech.tts_provider = "elevenlabs_flash"
    assert config.speech.stt_provider == "deepgram_flux"
    assert config.speech.tts_provider == "elevenlabs_flash"


def test_deepgram_url_generation_nova3_vs_flux():
    stt_nova3 = DeepgramSTT(model="nova-3", language="en", sample_rate=16000)
    url_nova3 = stt_nova3.get_connection_url()
    assert "model=nova-3" in url_nova3
    assert "sample_rate=16000" in url_nova3
    assert "conversational=true" not in url_nova3

    stt_flux = DeepgramSTT(model="flux-general-multi", endpointing_ms=350)
    url_flux = stt_flux.get_connection_url()
    assert "model=flux-general-multi" in url_flux
    assert "conversational=true" in url_flux
    assert "endpointing=350" in url_flux


def test_cartesia_payload_generation():
    tts_sonic = CartesiaTTS(model_id="sonic-3.6", voice_id="test-voice-uuid", sample_rate=24000)
    payload = tts_sonic.build_payload("Hello world")
    assert payload["model_id"] == "sonic-3.6"
    assert payload["transcript"] == "Hello world"
    assert payload["voice"]["id"] == "test-voice-uuid"
    assert payload["output_format"]["sample_rate"] == 24000


def test_elevenlabs_url_generation():
    tts_eleven = ElevenLabsTTS(model_id="eleven_flash_v2_5", voice_id="voice-xyz")
    url = tts_eleven.get_connection_url()
    assert "voice-xyz" in url
    assert "model_id=eleven_flash_v2_5" in url


@pytest.mark.asyncio
async def test_missing_credentials_raises_cleanly_without_crashing():
    # Verify that attempting to initialize cloud providers without keys raises MissingCredentialsError
    stt = DeepgramSTT(api_key=None, api_key_env="NON_EXISTENT_DEEPGRAM_KEY")
    with pytest.raises(MissingCredentialsError) as exc_info:
        await stt.initialize()
    assert exc_info.value.provider == "deepgram"

    tts = CartesiaTTS(api_key=None, api_key_env="NON_EXISTENT_CARTESIA_KEY")
    with pytest.raises(MissingCredentialsError) as exc_info:
        await tts.initialize()
    assert exc_info.value.provider == "cartesia"


@pytest.mark.asyncio
async def test_mock_speech_streaming():
    stt = MockSTT()
    await stt.initialize()

    stt.inject_transcript("Test transcription", is_final=True, end_of_turn=True)
    results = []
    async for res in stt.stream_results():
        results.append(res)
        break

    assert len(results) == 1
    assert results[0].text == "Test transcription"
    assert results[0].is_final is True
    assert results[0].end_of_turn is True
    await stt.close()

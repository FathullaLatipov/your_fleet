import numpy as np
import pytest

from voice_service.audio import FRAME_BYTES, TWILIO_RATE, pcm16_to_ulaw
from voice_service.config import Settings


@pytest.fixture
def settings() -> Settings:
    # _env_file=None: a developer's local .env must not leak into tests.
    return Settings(
        _env_file=None,
        anthropic_api_key=None,
        voicelab_api_key=None,
        twilio_account_sid=None,
        twilio_auth_token=None,
        kommo_access_token=None,
    )


def tone_frames(ms: int, amplitude: int = 6000) -> list[bytes]:
    n = TWILIO_RATE * ms // 1000
    t = np.arange(n) / TWILIO_RATE
    ulaw = pcm16_to_ulaw((amplitude * np.sin(2 * np.pi * 300 * t)).astype(np.int16))
    return [ulaw[i : i + FRAME_BYTES] for i in range(0, len(ulaw), FRAME_BYTES)]


def silence_frames(ms: int) -> list[bytes]:
    return tone_frames(ms, amplitude=0)

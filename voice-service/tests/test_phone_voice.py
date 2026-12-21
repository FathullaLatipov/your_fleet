"""The phone voice per language: VoiceLab for Uzbek, turned into 8 kHz mu-law."""

import numpy as np

from voice_service.audio import pcm16_to_ulaw, resample, ulaw_to_pcm16
from voice_service.speech.phone_voice import Downsampler, PhoneVoiceLab, phone_tts


def sine_24k(seconds: float, hz: float = 300.0) -> bytes:
    t = np.arange(int(24000 * seconds)) / 24000
    return (8000 * np.sin(2 * np.pi * hz * t)).astype("<i2").tobytes()


def test_streamed_downsampling_matches_doing_it_whole():
    audio = sine_24k(1.0)
    whole = Downsampler().feed(audio)
    down = Downsampler()
    pieces = b"".join(down.feed(audio[i : i + 1001]) for i in range(0, len(audio), 1001))
    assert pieces == whole  # odd chunk sizes, no seams
    assert abs(len(whole) - 8000) <= 1  # one second at 8 kHz
    # Same level as the old one-shot resampler, so the voice is as loud as before.
    old = ulaw_to_pcm16(pcm16_to_ulaw(resample(np.frombuffer(audio, "<i2"), 24000, 8000)))
    new = ulaw_to_pcm16(whole)
    assert abs(np.abs(new[200:-200]).mean() - np.abs(old[200:-200]).mean()) < 300


class FakeVoiceLab:
    def __init__(self, fail=False):
        self.fail, self.closed = fail, False

    async def voice_id(self, language):
        return "vl-uz"

    async def stream(self, text, language):
        if self.fail:
            raise RuntimeError("VoiceLab TTS error: overloaded")
        audio = sine_24k(0.3)
        for i in range(0, len(audio), 4800):
            yield audio[i : i + 4800]

    async def aclose(self):
        self.closed = True


class FakeEleven:
    async def stream(self, text, language):
        yield b"\xff" * 800

    async def aclose(self):
        pass


async def test_voicelab_speaks_mulaw_and_falls_back_to_elevenlabs(settings):
    tts = PhoneVoiceLab(settings, speech=FakeVoiceLab(), fallback_factory=FakeEleven)
    audio = b"".join([c async for c in tts.stream("Salom", "uz")])
    assert abs(len(audio) - 2400) <= 2 and tts.voice_id == "vl-uz" and tts.fallbacks == 0

    broken = PhoneVoiceLab(settings, speech=FakeVoiceLab(fail=True), fallback_factory=FakeEleven)
    audio = b"".join([c async for c in broken.stream("Salom", "uz")])
    assert audio == b"\xff" * 800 and broken.fallbacks == 1
    await broken.aclose()


def test_uzbek_calls_get_voicelab_and_english_elevenlabs(settings):
    settings.voicelab_api_key = "vlk_test"
    settings.elevenlabs_api_key = "el_test"
    assert isinstance(phone_tts(settings.for_language("uz")), PhoneVoiceLab)
    assert not isinstance(phone_tts(settings.for_language("en")), PhoneVoiceLab)
    settings.voicelab_api_key = None  # no VoiceLab key: ElevenLabs, never silence
    assert not isinstance(phone_tts(settings.for_language("uz")), PhoneVoiceLab)

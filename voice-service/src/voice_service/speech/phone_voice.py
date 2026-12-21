"""The agent's voice on a phone call, per language (PHONE_TTS_BY_LANGUAGE).

ElevenLabs speaks 8 kHz mu-law itself (`ulaw_8000`). VoiceLab, tuned for Uzbek, sends
24 kHz PCM16; `PhoneVoiceLab` turns that into 8 kHz mu-law as it streams, so the first
words go out as early as with ElevenLabs. If VoiceLab fails before any audio
(overloaded, out of credit), that line is spoken by ElevenLabs instead, so the caller
never hears silence.
"""

import numpy as np

from voice_service.audio import pcm16_to_ulaw
from voice_service.config import Settings

SRC_RATE, DST_RATE = 24000, 8000
STEP = SRC_RATE // DST_RATE
TAPS = 101


def _kernel() -> np.ndarray:
    """Low-pass at 0.45 x 8 kHz: what's above folds back as hiss when 24 kHz is thinned."""
    n = np.arange(TAPS) - (TAPS - 1) / 2
    kernel = np.sinc(2 * 0.45 * DST_RATE / SRC_RATE * n) * np.hamming(TAPS)
    return kernel / kernel.sum()


class Downsampler:
    """24 kHz PCM16 in, 8 kHz mu-law out, chunk by chunk with no seam between chunks:
    the filter keeps its last TAPS-1 input samples and the thinning keeps its phase."""

    def __init__(self) -> None:
        self._kernel = _kernel()
        self._history = np.zeros(TAPS - 1)
        self._phase = 0
        self._odd = b""  # a byte left over from a chunk of odd length

    def feed(self, pcm: bytes) -> bytes:
        pcm, self._odd = self._odd + pcm, b""
        if len(pcm) % 2:
            pcm, self._odd = pcm[:-1], pcm[-1:]
        if not pcm:
            return b""
        signal = np.concatenate([self._history, np.frombuffer(pcm, dtype="<i2")])
        self._history = signal[-(TAPS - 1) :]
        filtered = np.convolve(signal, self._kernel, mode="valid")
        out = filtered[self._phase :: STEP]
        self._phase = (self._phase - len(filtered)) % STEP
        return pcm16_to_ulaw(np.clip(np.round(out), -32768, 32767))


class PhoneVoiceLab:
    """VoiceLab's voice as 8 kHz mu-law, with ElevenLabs as the fallback per line."""

    def __init__(self, settings: Settings, speech=None, fallback_factory=None) -> None:
        if speech is None:
            from voice_service.speech.voicelab import VoiceLabSpeech

            speech = VoiceLabSpeech(settings)
        self._speech = speech
        self._fallback_factory = fallback_factory
        self._fallback = None
        self.voice_id: str | None = None  # in the call report once known
        self.fallbacks = 0

    async def stream(self, text: str, language: str):
        down = Downsampler()
        sent = False
        try:
            self.voice_id = self.voice_id or await self._speech.voice_id(language)
            async for chunk in self._speech.stream(text, language):
                audio = down.feed(chunk)
                if audio:
                    sent = True
                    yield audio
        except Exception:
            if sent or self._fallback_factory is None:
                raise
            self.fallbacks += 1
            if self._fallback is None:
                self._fallback = self._fallback_factory()
            async for chunk in self._fallback.stream(text, language):
                yield chunk

    async def aclose(self) -> None:
        for tts in (self._speech, self._fallback):
            if tts is not None:
                await tts.aclose()


def voice_choices(settings: Settings) -> list[dict[str, str]]:
    """What the board's call button offers: the default, VoiceLab, each ElevenLabs voice
    (only the providers with a key)."""
    choices = [{"value": "", "label": "Standart (o'zbekcha: VoiceLab, inglizcha: ElevenLabs)"}]
    if settings.voicelab_enabled:
        choices.append({"value": "voicelab", "label": "VoiceLab (ElevenLabs'siz)"})
    if settings.elevenlabs_api_key:
        choices += [
            {"value": f"elevenlabs:{name}", "label": f"ElevenLabs: {name}"}
            for name in settings.elevenlabs_voices
        ]
    return choices


def with_voice(settings: Settings, voice: str | None) -> Settings:
    """These call settings speaking in `voice` (a `voice_choices` value)."""
    if voice == "voicelab":
        return settings.model_copy(
            update={"phone_tts_by_language": {settings.language: "voicelab"}}
        )
    name = (voice or "").removeprefix("elevenlabs:")
    if voice and voice.startswith("elevenlabs:") and name in settings.elevenlabs_voices:
        return settings.model_copy(
            update={
                "phone_tts_by_language": {},
                "elevenlabs_voice_id": settings.elevenlabs_voices[name],
            }
        )
    return settings


def elevenlabs_phone(settings: Settings):
    from voice_service.speech.elevenlabs_tts import ElevenLabsStreamTTS

    return ElevenLabsStreamTTS(settings, output_format="ulaw_8000")


def phone_tts(settings: Settings):
    """PHONE_TTS_BY_LANGUAGE picks the voice for the call's language; ElevenLabs when
    unset or when the chosen provider has no key."""
    provider = settings.phone_tts_by_language.get(settings.language, "elevenlabs")
    if provider == "voicelab" and settings.voicelab_enabled:
        fallback = (lambda: elevenlabs_phone(settings)) if settings.elevenlabs_api_key else None
        return PhoneVoiceLab(settings, fallback_factory=fallback)
    return elevenlabs_phone(settings)

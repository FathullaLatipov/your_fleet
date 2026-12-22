import numpy as np

from voice_service.audio import pcm16_to_wav


class MockSpeech:
    """Stand-in for STT and TTS so the pipeline runs without a VoiceLab key.

    TTS returns a short quiet tone sized to the text; STT returns a fixed line.
    """

    def __init__(self, transcript: str = "Ha, eshitaman.") -> None:
        self.transcript = transcript

    async def transcribe(self, wav: bytes, language: str) -> str:
        return self.transcript

    async def synthesize(self, text: str, language: str) -> bytes:
        rate = 16000
        seconds = min(0.06 * max(len(text), 1), 8.0)
        t = np.arange(int(rate * seconds)) / rate
        tone = (800 * np.sin(2 * np.pi * 440 * t)).astype(np.int16)
        return pcm16_to_wav(tone, rate)

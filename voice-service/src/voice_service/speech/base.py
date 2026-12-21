from typing import Protocol


class SpeechToText(Protocol):
    async def transcribe(self, wav: bytes, language: str) -> str:
        """Return the transcript of one caller utterance (a WAV file)."""
        ...


class TextToSpeech(Protocol):
    async def synthesize(self, text: str, language: str) -> bytes:
        """Return the agent's line as a WAV file."""
        ...

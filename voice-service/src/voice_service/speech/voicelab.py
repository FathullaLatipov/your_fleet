"""VoiceLab (Aisha) realtime speech over WebSocket. https://docs.voicelab.uz

STT: one `wss://.../v1/stt/stream` session per caller utterance; 16 kHz PCM16 in,
`{"event":"final","text":...}` out after `commit`.
TTS: one `wss://.../v1/tts/stream` request per agent line; 24 kHz PCM16 frames
out until `{"event":"done"}`.
Server-side auth is the `xvl-api-key` header; the REST voice catalog uses Bearer.
"""

import json

import httpx
import numpy as np
from websockets.asyncio.client import connect

from voice_service.audio import normalize, pcm16_to_wav, resample, trim_silence, wav_to_pcm16
from voice_service.config import Settings

STT_RATE = 16000
TTS_RATE = 24000
CHUNK_BYTES = 3200  # 100 ms of 16 kHz PCM16, as in VoiceLab's examples
TTS_MAX_CHARS = 5000


class VoiceLabError(RuntimeError):
    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class VoiceLabStream:
    """One STT session fed while the caller is still talking: `open()` connects and
    starts as soon as speech begins, `send()` forwards audio as it arrives, and
    `finish()` commits, so only VoiceLab's own work is left after the caller stops."""

    def __init__(self, ws_base: str, headers: dict, language: str) -> None:
        self._url = f"{ws_base}/v1/stt/stream"
        self._headers, self._language = headers, language
        self._ws = None
        self._cm = None

    async def open(self) -> None:
        self._cm = connect(self._url, additional_headers=self._headers)
        self._ws = await self._cm.__aenter__()
        await VoiceLabSpeech._expect(self._ws, "ready")
        await self._ws.send(
            json.dumps(
                {
                    "type": "start",
                    "language": self._language,
                    "audio_format": "pcm_s16le",
                    "sample_rate": STT_RATE,
                    "channels": 1,
                }
            )
        )

    async def send(self, pcm16: bytes) -> None:
        for i in range(0, len(pcm16), CHUNK_BYTES):
            await self._ws.send(pcm16[i : i + CHUNK_BYTES])

    async def finish(self) -> str:
        try:
            await self._ws.send(json.dumps({"type": "commit"}))
            try:
                final = await VoiceLabSpeech._expect(self._ws, "final")
            except VoiceLabError as e:
                if e.code == "no_speech_detected":
                    return ""
                raise
            return (final.get("text") or "").strip()
        finally:
            await self.close()

    async def close(self) -> None:
        if self._cm is not None:
            cm, self._cm = self._cm, None
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass


class VoiceLabSpeech:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._ws_base = settings.voicelab_api_url.replace("https://", "wss://", 1).replace(
            "http://", "ws://", 1
        )
        self._headers = {"xvl-api-key": settings.voicelab_api_key or ""}
        self._http = http or httpx.AsyncClient(
            base_url=settings.voicelab_api_url, timeout=httpx.Timeout(15.0, connect=5.0)
        )
        self._voice_ids: dict[str, str] = {}

    async def transcribe(self, wav: bytes, language: str) -> str:
        samples, rate = wav_to_pcm16(wav)
        pcm = normalize(resample(samples, rate, STT_RATE)).astype("<i2").tobytes()
        async with connect(
            f"{self._ws_base}/v1/stt/stream", additional_headers=self._headers
        ) as ws:
            await self._expect(ws, "ready")
            await ws.send(
                json.dumps(
                    {
                        "type": "start",
                        "language": language,
                        "audio_format": "pcm_s16le",
                        "sample_rate": STT_RATE,
                        "channels": 1,
                    }
                )
            )
            for i in range(0, len(pcm), CHUNK_BYTES):
                await ws.send(pcm[i : i + CHUNK_BYTES])
            await ws.send(json.dumps({"type": "commit"}))
            try:
                final = await self._expect(ws, "final")
            except VoiceLabError as e:
                if e.code == "no_speech_detected":  # a cough, a click, or Enter pressed early
                    return ""
                raise
            return (final.get("text") or "").strip()

    def open_stream(self, language: str) -> VoiceLabStream:
        return VoiceLabStream(self._ws_base, self._headers, language)

    async def synthesize(self, text: str, language: str) -> bytes:
        voice_id = await self.voice_id(language)
        chunks: list[bytes] = []
        async with connect(
            f"{self._ws_base}/v1/tts/stream", additional_headers=self._headers
        ) as ws:
            await self._expect(ws, "ready")
            await ws.send(
                json.dumps(
                    {
                        "text": text[:TTS_MAX_CHARS],
                        "language": language,
                        "voice_id": voice_id,
                        "speed": 1,
                    }
                )
            )
            async for message in ws:
                if isinstance(message, bytes):
                    chunks.append(message)
                    continue
                event = json.loads(message)
                if event.get("event") == "done":
                    break
                if event.get("event") == "error":
                    raise VoiceLabError(f"VoiceLab TTS error: {event.get('code')}")
        pcm = b"".join(chunks)
        pcm = pcm[: len(pcm) - len(pcm) % 2]
        samples = trim_silence(np.frombuffer(pcm, dtype="<i2"), TTS_RATE)
        return pcm16_to_wav(samples, TTS_RATE)

    async def stream(self, text: str, language: str):
        """Lab voice: yields 24 kHz PCM16 frames as VoiceLab sends them (no trimming)."""
        voice_id = await self.voice_id(language)
        carry = b""
        async with connect(
            f"{self._ws_base}/v1/tts/stream", additional_headers=self._headers
        ) as ws:
            await self._expect(ws, "ready")
            await ws.send(
                json.dumps(
                    {
                        "text": text[:TTS_MAX_CHARS],
                        "language": language,
                        "voice_id": voice_id,
                        "speed": 1,
                    }
                )
            )
            async for message in ws:
                if isinstance(message, bytes):
                    chunk, carry = carry + message, b""
                    if len(chunk) % 2:
                        chunk, carry = chunk[:-1], chunk[-1:]
                    if chunk:
                        yield chunk
                    continue
                event = json.loads(message)
                if event.get("event") == "done":
                    break
                if event.get("event") == "error":
                    raise VoiceLabError(f"VoiceLab TTS error: {event.get('code')}")

    async def aclose(self) -> None:
        await self._http.aclose()

    async def voice_id(self, language: str) -> str:
        """The configured voice, or the first voice VoiceLab lists for the language."""
        if language in self._settings.voicelab_voice_ids:
            return self._settings.voicelab_voice_ids[language]
        if self._settings.voicelab_voice_id:
            return self._settings.voicelab_voice_id
        if language not in self._voice_ids:
            voices = await self.list_voices(language)
            if not voices:
                raise VoiceLabError(f"VoiceLab has no voices for language {language!r}")
            self._voice_ids[language] = voices[0]["id"]
        return self._voice_ids[language]

    async def list_voices(self, language: str) -> list[dict]:
        resp = await self._http.get(
            "/v1/voices",
            params={"language": language},
            headers={"Authorization": f"Bearer {self._settings.voicelab_api_key}"},
        )
        if resp.status_code == 402:
            raise VoiceLabError("VoiceLab: not enough credits (402). Top up the balance.")
        if resp.is_error:
            raise VoiceLabError(f"VoiceLab voices failed: HTTP {resp.status_code}")
        body = resp.json()
        if isinstance(body, list):
            return body
        for key in ("data", "voices", "items"):
            if isinstance(body.get(key), list):
                return body[key]
        return []

    @staticmethod
    async def _expect(ws, event_name: str) -> dict:
        async for message in ws:
            if isinstance(message, bytes):
                continue
            event = json.loads(message)
            if event.get("event") == event_name:
                return event
            if event.get("event") == "error":
                raise VoiceLabError(
                    f"VoiceLab error: {event.get('code')} {event.get('message')}",
                    code=event.get("code"),
                )
        raise VoiceLabError(f"VoiceLab closed the connection before {event_name!r}")

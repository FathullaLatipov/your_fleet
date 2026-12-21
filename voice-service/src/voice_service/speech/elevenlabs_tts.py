"""ElevenLabs text-to-speech, streamed (lab voice test; off unless LAB_TTS_PROVIDER=elevenlabs).

https://elevenlabs.io/docs/api-reference/text-to-speech/stream
POST /v1/text-to-speech/{voice_id}/stream?output_format=pcm_24000 with header
`xi-api-key`; the body is raw 24 kHz mono PCM16 as it is generated. Uzbek is
listed for eleven_v4 and eleven_v4_turbo only (models page, 2026-10). Telephony
can ask for `ulaw_8000` instead. `previous_text` carries the sentence before, so
sentences synthesized one by one keep one voice and intonation.
"""

import asyncio
import time
from dataclasses import dataclass

import httpx

BASE = "https://api.elevenlabs.io"
RATE = 24000
OUTPUT_FORMAT = "pcm_24000"


class ElevenLabsError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def request_body(
    text: str,
    model: str,
    language: str | None,
    previous_text: str | None = None,
    voice_settings: dict | None = None,
    seed: int | None = None,
) -> dict:
    body: dict = {"text": text, "model_id": model}
    if language:
        body["language_code"] = language
    if previous_text:
        body["previous_text"] = previous_text
    if voice_settings:
        body["voice_settings"] = voice_settings
    if seed is not None:
        body["seed"] = seed
    return body


@dataclass
class StreamStats:
    first_audio_s: float | None = None
    total_s: float = 0.0
    bytes: int = 0
    character_cost: int | None = None  # from the response header, when sent

    @property
    def audio_s(self) -> float:
        return self.bytes / 2 / RATE


async def stream_pcm(
    http: httpx.AsyncClient,
    api_key: str,
    voice_id: str,
    body: dict,
    output_format: str = OUTPUT_FORMAT,
    stats: StreamStats | None = None,
):
    """Yields audio chunks as they arrive; fills `stats` (first audio, cost) on the way."""
    stats = stats if stats is not None else StreamStats()
    started = time.monotonic()
    carry = b""
    try:
        async with http.stream(
            "POST",
            f"{BASE}/v1/text-to-speech/{voice_id}/stream",
            params={"output_format": output_format},
            json=body,
            headers={"xi-api-key": api_key},
        ) as resp:
            if resp.is_error:
                detail = (await resp.aread())[:300].decode("utf-8", "replace")
                raise ElevenLabsError(
                    f"ElevenLabs: HTTP {resp.status_code} {detail}", resp.status_code
                )
            cost = resp.headers.get("character-cost") or resp.headers.get("x-character-count")
            stats.character_cost = int(cost) if cost and cost.isdigit() else None
            async for chunk in resp.aiter_bytes():
                if output_format.startswith("pcm_"):  # keep whole 16-bit samples
                    chunk, carry = carry + chunk, b""
                    if len(chunk) % 2:
                        chunk, carry = chunk[:-1], chunk[-1:]
                if not chunk:
                    continue
                if stats.first_audio_s is None:
                    stats.first_audio_s = time.monotonic() - started
                stats.bytes += len(chunk)
                yield chunk
    except httpx.TimeoutException as e:
        raise ElevenLabsError("ElevenLabs: no answer in time") from e
    stats.total_s = time.monotonic() - started
    if not stats.bytes:
        raise ElevenLabsError("ElevenLabs: the answer had no audio")


def voice_not_found(e: ElevenLabsError) -> bool:
    """ElevenLabs answers 400 or 404 `voice_not_found` for a voice the key's account lacks."""
    return e.status in (400, 404) and "voice_not_found" in str(e)


async def warm_up(http: httpx.AsyncClient, api_key: str, voice_id: str, model: str) -> float:
    """A tiny request so ElevenLabs loads the voice now (a shared-library voice's first
    request took 5-9 s), not during the caller's first reply. Returns seconds taken."""
    started = time.monotonic()
    body = request_body("Salom.", model, "uz")
    async for _ in stream_pcm(http, api_key, voice_id, body):
        pass
    return time.monotonic() - started


class ElevenLabsStreamTTS:
    """Lab adapter with the same `stream(text, language)` / `aclose()` as the others.
    Sentences are requested in the order they are spoken, so each one is sent with
    the previous sentence as `previous_text`."""

    def __init__(
        self,
        settings,
        http: httpx.AsyncClient | None = None,
        output_format: str = OUTPUT_FORMAT,
    ) -> None:
        self.output_format = output_format  # "ulaw_8000" for the phone
        # Starter allows 3 concurrent requests per account (429 concurrent_limit_exceeded
        # in the phone simulation); 2 per session leaves room for a warm-up or the lab.
        self._slots = asyncio.Semaphore(2)
        self._key = settings.elevenlabs_api_key or ""
        self._key_2 = (getattr(settings, "elevenlabs_api_key_2", None) or "").strip()
        self.model = settings.elevenlabs_model
        voices = getattr(settings, "elevenlabs_voices", {}) or {}
        self.voice_id = settings.elevenlabs_voice_id or next(iter(voices.values()), "")
        self.voice_settings = settings.elevenlabs_voice_settings or None
        self._previous: str | None = None
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(keepalive_expiry=max(30.0, float(settings.lab_session_s))),
        )

    async def stream(self, text: str, language: str):
        if not self._key or not self.voice_id:
            raise ElevenLabsError("ElevenLabs: ELEVENLABS_API_KEY or ELEVENLABS_VOICE_ID unset")
        body = request_body(text, self.model, language, self._previous, self.voice_settings)
        self._previous = text
        async with self._slots:
            # The key this request uses: a filler synthesized alongside may switch
            # self._key while this one is in flight, and this one must still retry.
            key = self._key
            try:
                async for chunk in stream_pcm(
                    self._http, key, self.voice_id, body, self.output_format
                ):
                    yield chunk
                return
            except ElevenLabsError as e:
                # The voice lives in the second account: switch to its key for the call.
                if not (self._key_2 and self._key_2 != key and voice_not_found(e)):
                    raise
            self._key = self._key_2
            async for chunk in stream_pcm(
                self._http, self._key_2, self.voice_id, body, self.output_format
            ):
                yield chunk

    async def aclose(self) -> None:
        await self._http.aclose()

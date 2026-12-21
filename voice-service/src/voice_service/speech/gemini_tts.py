"""Gemini text-to-speech through the Interactions API (TTS quality test only).

https://ai.google.dev/gemini-api/docs/speech-generation
POST /v1beta/interactions with `response_format: {"type": "audio"}` and
`generation_config.speech_config: [{"voice": ...}]`. With `"stream": true` the
answer is server-sent events; `step.delta` events carry base64 audio/l16
chunks (24 kHz mono PCM16) and `interaction.completed` carries token usage.
"Northern Uzbek" is listed for gemini-3.8-flash-tts and -lite-tts.
"""

import asyncio
import base64
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import httpx

BASE = "https://generativelanguage.googleapis.com/v1beta"
RATE = 24000
MODELS = ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts")
# USD per 1M tokens on the paid tier (pricing page, through 2026-12-31).
# The free tier costs $0; these show what the same request would cost paid.
PAID_PRICE = {
    "gemini-3.8-flash-tts": {"in": 0.50, "out": 9.00},
    "gemini-3.8-flash-lite-tts": {"in": 0.50, "out": 6.00},
}


class GeminiTTSError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class TTSResult:
    pcm: bytes = b""
    first_audio_s: float | None = None
    total_s: float = 0.0
    usage: dict = field(default_factory=dict)
    service_tier: str | None = None

    @property
    def audio_s(self) -> float:
        return len(self.pcm) / 2 / RATE

    def paid_cost_usd(self, model: str) -> float | None:
        price = PAID_PRICE.get(model)
        if not price or not self.usage:
            return None
        tokens_in = self.usage.get("total_input_tokens", 0)
        tokens_out = self.usage.get("total_output_tokens", 0)
        return (tokens_in * price["in"] + tokens_out * price["out"]) / 1_000_000


def request_body(
    text: str, model: str, voice: str, style: str | None = None, sampling: dict | None = None
) -> dict:
    content: dict = {"type": "text", "text": text}
    if style:
        content["annotations"] = [{"type": "speech_metadata", "style": style}]
    return {
        "model": model,
        "stream": True,
        "input": [{"type": "user_input", "content": [content]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}], **(sampling or {})},
    }


def retry_after_s(message: str) -> float | None:
    """Seconds the API asks to wait, from "Please retry in 40s" in a 429 body."""
    match = re.search(r"retry in ([0-9.]+)\s*s", message)
    return float(match.group(1)) if match else None


async def synthesize_stream(
    http: httpx.AsyncClient,
    api_key: str,
    text: str,
    model: str,
    voice: str,
    style: str | None,
    on_chunk: Callable[[bytes], Awaitable[None]] | None = None,
    sampling: dict | None = None,
) -> TTSResult:
    """One streamed request; times the first audio chunk (as it reaches this server)
    apart from the whole answer. `on_chunk` gets each PCM chunk the moment it arrives."""
    result = TTSResult()
    chunks: list[bytes] = []
    started = time.monotonic()
    try:
        async with http.stream(
            "POST",
            f"{BASE}/interactions",
            json=request_body(text, model, voice, style, sampling),
            headers={"x-goog-api-key": api_key},
        ) as resp:
            if resp.is_error:
                body = (await resp.aread())[:300].decode("utf-8", "replace")
                raise GeminiTTSError(
                    f"Gemini TTS: HTTP {resp.status_code} {body}", resp.status_code
                )
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:])
                except ValueError:
                    continue
                delta = event.get("delta") or {}
                if delta.get("type") == "audio" and delta.get("data"):
                    if result.first_audio_s is None:
                        result.first_audio_s = time.monotonic() - started
                    chunk = base64.b64decode(delta["data"])
                    chunks.append(chunk)
                    if on_chunk:
                        await on_chunk(chunk)
                interaction = event.get("interaction") or {}
                if interaction.get("usage"):
                    result.usage = interaction["usage"]
                    result.service_tier = interaction.get("service_tier")
                if event.get("event_type") == "error" or "error" in event:
                    raise GeminiTTSError(f"Gemini TTS: {str(event.get('error', event))[:300]}")
    except httpx.TimeoutException as e:
        raise GeminiTTSError("Gemini TTS: no answer in time") from e
    result.total_s = time.monotonic() - started
    result.pcm = b"".join(chunks)
    if not result.pcm:
        raise GeminiTTSError("Gemini TTS: the answer had no audio")
    return result


class GeminiStreamTTS:
    """Lab adapter: `stream(text, language)` yields 24 kHz PCM16 chunks as Gemini sends
    them. One kept-alive HTTP client serves the whole session. The language comes
    from the text itself; Gemini needs no language code."""

    def __init__(self, settings, http: httpx.AsyncClient | None = None) -> None:
        self._key = settings.gemini_api_key or ""
        self.model = settings.gemini_tts_model
        self.voice = settings.gemini_tts_voice
        self.style = settings.gemini_tts_style or None
        self.sampling = {
            k: v
            for k, v in (
                ("temperature", getattr(settings, "gemini_tts_temperature", None)),
                ("seed", getattr(settings, "gemini_tts_seed", None)),
            )
            if v is not None
        }
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0),
            limits=httpx.Limits(keepalive_expiry=max(30.0, float(settings.lab_session_s))),
        )

    async def stream(self, text: str, language: str):
        queue: asyncio.Queue = asyncio.Queue()

        async def on_chunk(chunk: bytes) -> None:
            await queue.put(chunk)

        async def run() -> None:
            try:
                await synthesize_stream(
                    self._http,
                    self._key,
                    text,
                    self.model,
                    self.voice,
                    self.style,
                    on_chunk,
                    self.sampling,
                )
                await queue.put(None)
            except Exception as e:
                await queue.put(e)

        task = asyncio.create_task(run())
        try:
            while (item := await queue.get()) is not None:
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            if not task.done():
                task.cancel()

    async def aclose(self) -> None:
        await self._http.aclose()

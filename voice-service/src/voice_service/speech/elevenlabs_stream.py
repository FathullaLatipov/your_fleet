"""ElevenLabs Scribe realtime speech-to-text: one WebSocket for the whole call.

The phone pushes 16 kHz mono PCM16 as the caller talks; it goes on in 100 ms
`input_audio_chunk` messages. ElevenLabs' own VAD closes a segment once the caller
has been quiet for `silence_ms` and sends `committed_transcript`, then (with
include_timestamps) `committed_transcript_with_timestamps`, whose words carry
start/end in seconds from the start of the stream. The timestamped one is the
final; the plain one only stands in when its twin does not follow (TWIN_WAIT_S).
Checked against the live API on 2026-12-25: the twin came 20 ms after the plain one.

Protocol: https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime
Auth is the `xi-api-key` header; the key needs the Speech to Text permission.
The key is never put in an error message or a log line.
"""

import asyncio
import base64
import contextlib
import json
from collections.abc import Callable
from urllib.parse import urlencode

from websockets.asyncio.client import connect

from voice_service.config import Settings
from voice_service.speech.azure_stream import Final

SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100 ms of 16 kHz PCM16
TWIN_WAIT_S = 0.3  # how long a plain commit waits for its timestamped twin
SILENCE_RANGE_S = (0.3, 3.0)  # vad_silence_threshold_secs the API accepts
STOP_FLUSH_S = 2.0
ERROR_TYPES = frozenset(
    {
        "error",
        "auth_error",
        "quota_exceeded",
        "commit_throttled",
        "unaccepted_terms",
        "rate_limited",
        "queue_overflow",
        "resource_exhausted",
        "session_time_limit_exceeded",
        "input_error",
        "invalid_request",
        "chunk_size_exceeded",
        "insufficient_audio_activity",
        "transcriber_error",
    }
)


class ElevenLabsStreamError(RuntimeError):
    pass


class ElevenLabsStreamingSTT:
    def __init__(
        self,
        settings: Settings,
        language: str,
        on_final: Callable[[Final], None],
        on_partial: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        phrases: list[str] | None = None,  # no vocabulary biasing here yet
        silence_ms: int = 600,
    ) -> None:
        if not settings.elevenlabs_api_key:
            raise ElevenLabsStreamError("ElevenLabs STT: ELEVENLABS_API_KEY is not set")
        self._settings = settings
        self._language = language
        self._on_final, self._on_partial, self._on_error = on_final, on_partial, on_error
        low, high = SILENCE_RANGE_S
        self._silence_s = min(high, max(low, silence_ms / 1000))
        self._ws = None
        self._buf = bytearray()
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._pushed_s = 0.0
        self._pending: asyncio.TimerHandle | None = None
        self._stopping = False
        self._broken = False

    def url(self) -> str:
        query = {
            "model_id": self._settings.elevenlabs_stt_model,
            "audio_format": f"pcm_{SAMPLE_RATE}",
            "commit_strategy": "vad",
            "vad_silence_threshold_secs": f"{self._silence_s:g}",
            "language_code": self._language,
            "include_timestamps": "true",
        }
        return f"{self._settings.elevenlabs_stt_url}?{urlencode(query)}"

    async def start(self) -> None:
        try:
            self._ws = await connect(
                self.url(), additional_headers={"xi-api-key": self._settings.elevenlabs_api_key}
            )
        except Exception as e:  # type only: the handshake error may echo request details
            raise ElevenLabsStreamError(
                f"ElevenLabs STT: could not connect ({type(e).__name__})"
            ) from None
        self._tasks = [
            asyncio.create_task(self._reader()),
            asyncio.create_task(self._sender()),
        ]

    def push(self, pcm16: bytes) -> None:
        if self._stopping or self._broken:
            return
        self._buf += pcm16
        self._pushed_s += len(pcm16) / (2 * SAMPLE_RATE)
        while len(self._buf) >= CHUNK_BYTES:
            self._queue.put_nowait(bytes(self._buf[:CHUNK_BYTES]))
            del self._buf[:CHUNK_BYTES]

    async def stop(self) -> None:
        """Sends what is left, closes the socket; safe to call more than once."""
        if self._stopping:
            return
        self._stopping = True
        if self._buf:
            self._queue.put_nowait(bytes(self._buf))
            self._buf.clear()
        self._queue.put_nowait(None)
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        reader, sender = (self._tasks + [None, None])[:2]
        if sender is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(sender, STOP_FLUSH_S)
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if reader is not None:
            reader.cancel()
            with contextlib.suppress(BaseException):
                await reader

    # -- internals -------------------------------------------------------------------

    def _error(self, message: str) -> None:
        if self._on_error:
            self._on_error(message[:300])

    async def _sender(self) -> None:
        while True:
            chunk = await self._queue.get()
            if chunk is None or self._broken:
                return
            try:
                await self._ws.send(
                    json.dumps(
                        {
                            "message_type": "input_audio_chunk",
                            "audio_base_64": base64.b64encode(chunk).decode("ascii"),
                            "commit": False,
                            "sample_rate": SAMPLE_RATE,
                        }
                    )
                )
            except Exception:
                return  # the reader reports the dropped connection

    async def _reader(self) -> None:
        try:
            async for raw in self._ws:
                with contextlib.suppress(ValueError, TypeError, AttributeError):
                    self._handle(json.loads(raw))
        except Exception:
            pass
        if not self._stopping:
            self._broken = True
            self._error("ElevenLabs STT: connection closed")

    def _handle(self, msg: dict) -> None:
        kind = msg.get("message_type")
        if kind == "partial_transcript":
            text = (msg.get("text") or "").strip()
            if text and self._on_partial:
                self._on_partial(text)
        elif kind == "committed_transcript_with_timestamps":
            if self._pending is not None:
                self._pending.cancel()
                self._pending = None
            self._emit(msg.get("text") or "", msg.get("words"))
        elif kind == "committed_transcript":
            text = msg.get("text") or ""
            if text.strip():
                if self._pending is not None:  # an earlier plain commit never got its twin
                    self._pending.cancel()
                loop = asyncio.get_running_loop()
                self._pending = loop.call_later(TWIN_WAIT_S, self._emit_plain, text)
        elif kind in ERROR_TYPES:
            self._error(f"ElevenLabs STT: {kind} {msg.get('error') or ''}".strip())

    def _emit_plain(self, text: str) -> None:
        self._pending = None
        self._emit(text, None)

    def _emit(self, text: str, words) -> None:
        text = text.strip()
        if not text:
            return
        timed = [
            w
            for w in (words or [])
            if isinstance(w, dict)
            and w.get("type", "word") == "word"
            and isinstance(w.get("start"), int | float)
            and isinstance(w.get("end"), int | float)
        ]
        if timed:
            start, end = float(timed[0]["start"]), float(timed[-1]["end"])
        else:  # VAD commits `silence_s` after the caller stopped
            end = max(0.0, self._pushed_s - self._silence_s)
            start = end
        self._on_final(Final(text, start, end))

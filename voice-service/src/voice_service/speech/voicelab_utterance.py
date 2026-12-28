"""VoiceLab STT for the live lab (LAB_STT_PROVIDER=voicelab).

VoiceLab transcribes one utterance per session (audio in, `commit`, final text out),
so the stream is cut here: 20 ms windows of 16 kHz PCM16, speech when the level is
above `threshold`, and the utterance ends after `silence_ms` of quiet (or is cut at
MAX_UTTERANCE_MS: VoiceLab rejects audio over 35 s, and a voicemail greeting runs
longer). Each utterance comes back as a `Final`, the same shape Azure's streaming
recognizer gives, so callers treat both alike. A failed request (VoiceLab
"overloaded", a dropped socket) is sent again whole after RETRY_DELAYS; only then is it
reported through `on_error`.

Streaming (the default with the real VoiceLab client): the session opens when speech
starts and audio goes out as it arrives, so after the caller stops only `commit` and
VoiceLab's own work remain (measured 0.15-0.25 s sooner than sending it whole then).
The level can't be normalized over a whole utterance there; one gain, from the first
loud window, is used for all of it. Finals are delivered in utterance order.
"""

import asyncio
from collections.abc import Callable

import numpy as np

from voice_service.audio import pcm16_to_wav, rms
from voice_service.speech.azure_stream import Final

RATE = 16000
WINDOW_BYTES = RATE * 2 // 50  # 20 ms
MIN_SPEECH_MS = 200
MAX_UTTERANCE_MS = 30_000
TARGET_PEAK = 0.9 * 32767
MAX_GAIN = 4.0
END = object()
# VoiceLab sometimes answers "overloaded, retry shortly": the utterance is sent again
# whole after these pauses before it counts as lost (the caller is asked to repeat).
RETRY_DELAYS = (0.4, 1.0)
# VoiceLab has no partial transcripts, so a caller talking over the agent was never
# noticed (a phone call stops the agent on a partial of a couple of words). This
# partial stands in for one once the caller has kept talking PHONE_BARGE_IN_MS.
STILL_TALKING = "……"
# ...and only if it is about as loud as the caller usually is (PHONE_BARGE_IN_LEVEL
# of their median utterance level): the caller speaks into the phone, while someone
# beside them, the cab's noise or the agent's own voice coming back is quieter.
LEVEL_UTTERANCES = 15  # the caller's level is the median of this many recent ones
# Errors a retry can't fix (account problems): reported at once.
PERMANENT = ("insufficient_credits", "invalid_api_key", "unauthorized", "402", "401")


class VoiceLabUtteranceSTT:
    # VoiceLab hears "Assalomu alaykum" in line noise, so a greeting out of nowhere
    # mid-call is ignored for it (phone_live). Other STTs: it is a person checking the line.
    hears_greetings_in_noise = True

    def __init__(
        self,
        settings,
        language: str,
        on_final: Callable[[Final], None],
        on_partial: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        phrases: list[str] | None = None,
        silence_ms: int = 600,
        speech=None,
        threshold: float = 500.0,
    ) -> None:
        if speech is None:
            from voice_service.speech.voicelab import VoiceLabSpeech

            speech = VoiceLabSpeech(settings)
        self._speech = speech
        self.language = language
        self._on_final, self._on_partial, self._on_error = on_final, on_partial, on_error
        self.silence_ms, self.threshold = silence_ms, threshold
        self.barge_in_ms = getattr(settings, "phone_barge_in_ms", 0)
        self.barge_in_level = getattr(settings, "phone_barge_in_level", 0.0)
        self._levels: list[float] = []  # mean loudness of the caller's recent utterances
        self._loud_sum = 0.0  # this utterance's loud windows, summed
        self._buffer = b""
        self._utterance: list[bytes] = []
        self._speech_ms = self._quiet_ms = 0
        self._start_s = 0.0
        self._pos_s = 0.0  # audio seconds received so far
        self._tasks: list[asyncio.Task] = []
        self._lock = asyncio.Lock()  # one VoiceLab request at a time, in order
        self.streaming = hasattr(speech, "open_stream")
        self._queue: asyncio.Queue | None = None  # the streaming utterance's audio
        self._gain = 1.0
        self._last: asyncio.Task | None = None

    async def start(self) -> None:
        pass

    def push(self, pcm16: bytes) -> None:
        self._buffer += pcm16
        while len(self._buffer) >= WINDOW_BYTES:
            window, self._buffer = self._buffer[:WINDOW_BYTES], self._buffer[WINDOW_BYTES:]
            self._window(window)

    def caller_level(self) -> float | None:
        """Median loudness of the caller's recent utterances (None until there are 3)."""
        return float(np.median(self._levels)) if len(self._levels) >= 3 else None

    def _loud_enough(self) -> bool:
        level = self.caller_level()
        if not self.barge_in_level or level is None:
            return True
        return self._loud_sum / (self._speech_ms // 20) >= self.barge_in_level * level

    def _window(self, window: bytes) -> None:
        level = rms(np.frombuffer(window, dtype="<i2"))
        loud = level >= self.threshold
        self._pos_s += 0.02
        if loud:
            if not self._utterance:
                self._start_s = self._pos_s - 0.02
                if self._on_partial:
                    self._on_partial("…")
                if self.streaming:
                    self._open(window)
            self._utterance.append(window)
            self._stream(window)
            self._speech_ms += 20
            self._loud_sum += level
            self._quiet_ms = 0
            if (
                self._on_partial
                and self.barge_in_ms
                and self._speech_ms - 20 < self.barge_in_ms <= self._speech_ms
                and self._loud_enough()
            ):
                self._on_partial(STILL_TALKING)
            if len(self._utterance) * 20 >= MAX_UTTERANCE_MS:
                self._flush(self._pos_s)
            return
        if not self._utterance:
            return
        self._utterance.append(window)  # trailing quiet keeps the last word whole
        self._stream(window)
        self._quiet_ms += 20
        if self._quiet_ms < self.silence_ms:
            return
        self._flush(self._pos_s - self._quiet_ms / 1000)

    def _flush(self, end_s: float) -> None:
        audio, speech_ms = b"".join(self._utterance), self._speech_ms
        level = None  # this utterance against the caller's usual loudness (1.0: as usual)
        if speech_ms >= MIN_SPEECH_MS:
            mean = self._loud_sum / (speech_ms // 20)
            usual = self.caller_level()
            level = round(mean / usual, 2) if usual else None
            self._levels = [*self._levels, mean][-LEVEL_UTTERANCES:]
        self._utterance, self._speech_ms, self._quiet_ms = [], 0, 0
        self._loud_sum = 0.0
        if self._queue is not None:
            end = end_s if speech_ms >= MIN_SPEECH_MS else None
            self._queue.put_nowait((END, end, level))
            self._queue = None
            return
        if speech_ms >= MIN_SPEECH_MS:
            task = self._send(audio, self._start_s, end_s, level)
            self._tasks.append(asyncio.create_task(task))

    # -- streaming ---------------------------------------------------------------------

    def _open(self, first: bytes) -> None:
        peak = float(np.max(np.abs(np.frombuffer(first, dtype="<i2").astype(np.int32))))
        self._gain = min(MAX_GAIN, TARGET_PEAK / peak) if peak else 1.0
        self._gain = max(self._gain, 1.0)
        self._queue = asyncio.Queue()
        previous, self._last = self._last, None
        task = asyncio.create_task(self._stream_utterance(self._queue, self._start_s, previous))
        self._last = task
        self._tasks.append(task)

    def _stream(self, window: bytes) -> None:
        if self._queue is None:
            return
        if self._gain != 1.0:
            samples = np.frombuffer(window, dtype="<i2").astype(np.float32) * self._gain
            window = np.clip(samples, -32768, 32767).astype("<i2").tobytes()
        self._queue.put_nowait(window)

    async def _stream_utterance(self, queue: asyncio.Queue, start_s: float, previous) -> None:
        session = self._speech.open_stream(self.language)
        text, end_s, failed, level = "", None, None, None
        heard: list[bytes] = []  # everything sent, for a retry
        broken: Exception | None = None
        try:
            await session.open()
        except Exception as e:
            broken = e
        while True:  # keep collecting the utterance even if the session broke
            item = await queue.get()
            chunks = [item]
            while not queue.empty() and not isinstance(chunks[-1], tuple):
                chunks.append(queue.get_nowait())
            audio = b"".join(c for c in chunks if isinstance(c, bytes))
            if audio:
                heard.append(audio)
                if broken is None:
                    try:
                        await session.send(audio)
                    except Exception as e:
                        broken = e
            if isinstance(chunks[-1], tuple):
                _, end_s, level = chunks[-1]
                break
        if end_s is None:  # too short to be speech
            await session.close()
            return
        if broken is None:
            try:
                text = await session.finish()
            except Exception as e:
                broken = e
        else:
            await session.close()
        if broken is not None:
            text, failed = await self._retry(b"".join(heard), broken)
        if previous is not None:  # keep finals in the order they were spoken
            try:
                await previous
            except BaseException:
                pass
        if failed:
            if self._on_error:
                self._on_error(failed)
        elif text:
            self._on_final(Final(text, start_s, end_s, level))

    async def _retry(self, audio: bytes, error: Exception) -> tuple[str, str | None]:
        """(text, None) once a retry works, else ("", the last error)."""
        wav = pcm16_to_wav(np.frombuffer(audio, dtype="<i2"), RATE)
        if any(word in str(error).lower() for word in PERMANENT):
            return "", f"VoiceLab STT: {error}"[:300]
        for delay in RETRY_DELAYS:
            await asyncio.sleep(delay)
            try:
                return (await self._speech.transcribe(wav, self.language)).strip(), None
            except Exception as e:
                error = e
        return "", f"VoiceLab STT: {error}"[:300]

    async def _send(
        self, audio: bytes, start_s: float, end_s: float, level: float | None = None
    ) -> None:
        async with self._lock:
            try:
                wav = pcm16_to_wav(np.frombuffer(audio, dtype="<i2"), RATE)
                text = (await self._speech.transcribe(wav, self.language)).strip()
            except Exception as e:
                text, failed = await self._retry(audio, e)
                if failed:
                    if self._on_error:
                        self._on_error(failed)
                    return
            if text:
                self._on_final(Final(text, start_s, end_s, level))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except BaseException:
                pass
        self._tasks = []

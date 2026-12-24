"""Live lab session over one WebSocket: streaming STT, streaming Claude, streaming TTS.

Browser -> server: {"type": "start", "language", "vocabulary", "silence_ms"}, then
binary 16 kHz mono PCM16 frames for the whole session (silence while the agent
speaks), {"type": "play_start", "turn"} when a turn's audio really starts
playing, {"type": "idle", "turn"} when it has finished, {"type": "stop"}.

Server -> browser: JSON events (partial, final, sentence, reply_done, tts_start,
turn_audio_end, timings, error, ended) and binary 24 kHz mono PCM16 audio
chunks, strictly in order: one TTS worker speaks one sentence after another,
so voices never overlap.

Per turn the server measures, from the end of the caller's speech (Azure's own
offset in the audio stream): the final transcript (silence wait + recognition),
Claude's first text, the first finished sentence, the first TTS audio chunk and
the moment the browser starts playing it.
"""

import asyncio
import contextlib
import json
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import WebSocket, WebSocketDisconnect

from voice_service.brain import build_brain, usage_cost_usd
from voice_service.config import Settings
from voice_service.prompts import opening_line, repeat_line
from voice_service.speech.azure_stream import AzureStreamingSTT, Final
from voice_service.speech.azure_tts import STREAM_RATE, AzureTTS
from voice_service.speech.guard import unclear
from voice_service.speech.pronounce import for_tts
from voice_service.speech.vocabulary import vocabulary

LANGUAGES = ("uz", "en")
SILENCE_RANGE = (300, 2000)
END = object()  # marks the end of a turn's sentences in the speech queue
USAGE_LOG = Path(".cache/claude-usage.jsonl")  # token counts only, never text (gitignored)


def log_usage(model: str, turn: int, usage: dict, cost: float | None) -> None:
    try:
        USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        row = {"at": time.time(), "model": model, "turn": turn, **usage, "usd": cost}
        with USAGE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


@dataclass
class TurnClock:
    turn: int
    speech_end: float | None = None
    final_at: float | None = None
    first_text: float | None = None
    first_sentence: float | None = None
    first_audio: float | None = None
    play_start: float | None = None
    extra: dict = field(default_factory=dict)

    def report(self) -> dict:
        base = self.speech_end if self.speech_end is not None else self.final_at

        def since(t):
            return None if t is None or base is None else round((t - base) * 1000)

        return {
            "turn": self.turn,
            "stt_final_ms": since(self.final_at),  # includes the silence wait
            "claude_first_text_ms": since(self.first_text),
            "first_sentence_ms": since(self.first_sentence),
            "tts_first_audio_ms": since(self.first_audio),
            "play_start_ms": since(self.play_start),  # = total wait the caller hears
            **self.extra,
        }


def default_stt_factory(settings, language, on_final, on_partial, on_error, phrases, silence_ms):
    """STT_BY_LANGUAGE, else LAB_STT_PROVIDER: azure or elevenlabs (streaming), or
    voicelab (cut into utterances here). Azure without a key falls back to VoiceLab."""
    provider = settings.stt_by_language.get(language, settings.lab_stt_provider)
    if provider == "elevenlabs":
        from voice_service.speech.elevenlabs_stream import ElevenLabsStreamingSTT

        return ElevenLabsStreamingSTT(
            settings, language, on_final, on_partial, on_error, phrases, silence_ms
        )
    if provider == "azure" and not settings.azure_speech_enabled and settings.voicelab_enabled:
        provider = "voicelab"
    if provider == "voicelab":
        from voice_service.speech.voicelab_utterance import VoiceLabUtteranceSTT

        return VoiceLabUtteranceSTT(
            settings, language, on_final, on_partial, on_error, phrases, silence_ms
        )
    return AzureStreamingSTT(
        settings,
        language,
        on_final=on_final,
        on_partial=on_partial,
        on_error=on_error,
        phrases=phrases,
        silence_ms=silence_ms,
    )


def default_tts_factory(settings: Settings):
    """LAB_TTS_PROVIDER picks the voice: gemini (default here) or azure."""
    if settings.lab_tts_provider == "gemini":
        from voice_service.speech.gemini_tts import GeminiStreamTTS

        return GeminiStreamTTS(settings)
    if settings.lab_tts_provider == "voicelab":
        from voice_service.speech.voicelab import VoiceLabSpeech

        return VoiceLabSpeech(settings)
    if settings.lab_tts_provider == "elevenlabs":
        from voice_service.speech.elevenlabs_tts import ElevenLabsStreamTTS

        return ElevenLabsStreamTTS(settings)
    return AzureTTS(settings)


async def run_live(
    ws: WebSocket, settings: Settings, stt_factory=default_stt_factory, tts_factory=None
) -> None:
    await ws.accept()
    send_lock = asyncio.Lock()

    async def send(event: dict | bytes) -> None:
        async with send_lock:
            if isinstance(event, bytes):
                await ws.send_bytes(event)
            else:
                await ws.send_text(json.dumps(event, ensure_ascii=False))

    try:
        start = json.loads(await ws.receive_text())
    except (WebSocketDisconnect, ValueError):
        return
    language = start.get("language", "uz")
    silence_ms = int(start.get("silence_ms") or settings.lab_silence_ms)
    if language not in LANGUAGES or not SILENCE_RANGE[0] <= silence_ms <= SILENCE_RANGE[1]:
        await send({"type": "error", "where": "start", "message": "bad language or silence_ms"})
        await ws.close()
        return
    call = settings.for_language(language)
    voice = start.get("voice")
    if call.lab_tts_provider == "elevenlabs" and voice in call.elevenlabs_voices:
        call = call.model_copy(update={"elevenlabs_voice_id": call.elevenlabs_voices[voice]})
    phrases = vocabulary(call) if start.get("vocabulary") else None

    brain = build_brain(call)
    line = opening_line(call.company_name, None, language)
    brain.start(line)
    tts = (tts_factory or default_tts_factory)(call)
    finals: asyncio.Queue[Final] = asyncio.Queue()
    speech: asyncio.Queue = asyncio.Queue()
    clocks: dict[int, TurnClock] = {}
    state = {"turn": 0, "busy": True, "audio_s": 0.0, "repeats": 0}
    # (audio seconds received so far, wall time it arrived): maps Azure's audio offsets
    # to the moment that audio actually reached us, even if the stream drifts.
    arrivals: deque[tuple[float, float]] = deque(maxlen=6000)

    def wall_time(audio_s: float) -> float | None:
        for at, wall in arrivals:
            if at >= audio_s:
                return wall
        return arrivals[-1][1] if arrivals else None

    loop = asyncio.get_running_loop()
    merge_chars = settings.lab_tts_merge_chars
    pending: dict[int, str] = {}  # turn -> sentences waiting to be joined
    sentences_seen: dict[int, int] = {}
    filler_pcm: list[bytes] = []

    def on_final(final: Final) -> None:
        finals.put_nowait(final)

    def on_partial(text: str) -> None:
        loop.create_task(send({"type": "partial", "text": text}))

    def on_error(message: str) -> None:
        loop.create_task(send({"type": "error", "where": "stt", "message": message}))

    stt = None
    tasks: list[asyncio.Task] = []
    fetchers: list[asyncio.Task] = []
    ended = "stop"
    try:
        try:
            stt = stt_factory(call, language, on_final, on_partial, on_error, phrases, silence_ms)
            await stt.start()
        except Exception as e:
            await send({"type": "error", "where": "stt", "message": str(e)[:300]})
            ended = "stt failed"
            return

        async def fetch(turn: int, text: str, out: asyncio.Queue) -> None:
            """Synthesize one sentence into `out` (chunks, then None or the error).

            Started the moment the sentence exists, so the next sentence is already
            being synthesized while the current one plays (Gemini takes ~2 s to the
            first audio; one after another would leave gaps between sentences).
            """
            try:
                async for chunk in tts.stream(for_tts(text, language), language):
                    clock = clocks.get(turn)
                    if clock and clock.first_audio is None:
                        clock.first_audio = time.monotonic()
                    await out.put(chunk)
                await out.put(None)
            except Exception as e:  # shown, never replaced by anything
                await out.put(e)

        async def speaker() -> None:
            """One sentence after another; the browser gets PCM in exactly this order."""
            while True:
                item = await speech.get()
                if item[1] is END:
                    await send({"type": "turn_audio_end", "turn": item[0]})
                    continue
                turn, text, chunks = item
                await send({"type": "tts_start", "turn": turn, "text": text, "rate": STREAM_RATE})
                while (chunk := await chunks.get()) is not None:
                    if isinstance(chunk, Exception):
                        await send({"type": "error", "where": "tts", "message": str(chunk)[:300]})
                        break
                    await send(chunk)

        async def speak(turn: int, text: str) -> None:
            chunks: asyncio.Queue = asyncio.Queue()
            fetchers.append(asyncio.create_task(fetch(turn, text, chunks)))
            await speech.put((turn, text, chunks))

        async def say(turn: int, sentence: str) -> None:
            clock = clocks[turn]
            if clock.first_sentence is None:
                clock.first_sentence = time.monotonic()
            await send({"type": "sentence", "turn": turn, "text": sentence})
            seen = sentences_seen[turn] = sentences_seen.get(turn, 0) + 1
            if not merge_chars or seen == 1:  # the first sentence never waits
                await speak(turn, sentence)
                return
            joined = (pending.get(turn, "") + " " + sentence).strip()
            if len(joined) >= merge_chars:
                pending.pop(turn, None)
                await speak(turn, joined)
            else:
                pending[turn] = joined

        async def end_turn(turn: int) -> None:
            if pending.get(turn):
                await speak(turn, pending.pop(turn))
            await speech.put((turn, END))

        async def play_filler(turn: int) -> None:
            """The same cached phrase every turn; never counted as the reply's audio."""
            if not filler_pcm:
                return
            chunks: asyncio.Queue = asyncio.Queue()
            for chunk in filler_pcm:
                chunks.put_nowait(chunk)
            chunks.put_nowait(None)
            clocks[turn].extra["filler"] = True
            await speech.put((turn, settings.lab_filler, chunks))

        async def thinker() -> None:
            while True:
                final = await finals.get()
                now = time.monotonic()
                if state["busy"]:
                    await send({"type": "ignored", "text": final.text})
                    continue
                state["busy"] = True
                state["turn"] += 1
                turn = state["turn"]
                # When the audio holding the end of speech arrived. A final can't precede it.
                end_wall = wall_time(final.speech_end_s)
                speech_end = None if end_wall is None else min(now, end_wall)
                clock = clocks[turn] = TurnClock(turn, speech_end=speech_end, final_at=now)
                await send({"type": "final", "turn": turn, "text": final.text})
                await play_filler(turn)
                if unclear(final.text, language):
                    clock.first_text = time.monotonic()
                    clock.extra["reasked"] = True
                    await say(turn, repeat_line(language, state["repeats"]))
                    state["repeats"] += 1
                    actions: list = []
                    reply_text = ""
                else:

                    def first_text(clock=clock) -> None:
                        clock.first_text = time.monotonic()

                    result = await brain.reply(
                        final.text,
                        on_sentence=lambda s, turn=turn: say(turn, s),
                        on_first_text=first_text,
                    )
                    actions = [{"name": a.name, "input": a.input} for a in result.actions]
                    reply_text = result.text
                    if result.usage:
                        cost = usage_cost_usd(call.active_llm_model, result.usage)
                        clock.extra["claude_tokens"] = result.usage
                        clock.extra["claude_usd"] = None if cost is None else round(cost, 5)
                        log_usage(call.active_llm_model, turn, result.usage, cost)
                    if result.ends_call:
                        clock.extra["ends_call"] = True
                await send(
                    {"type": "reply_done", "turn": turn, "text": reply_text, "actions": actions}
                )
                await end_turn(turn)

        async def deadline() -> None:
            await asyncio.sleep(settings.lab_session_s)

        clocks[0] = TurnClock(0, final_at=time.monotonic())
        await send(
            {"type": "started", "session_s": settings.lab_session_s, "silence_ms": silence_ms}
        )
        await say(0, line)
        await end_turn(0)
        if settings.lab_filler:  # synthesized while the greeting plays

            async def make_filler() -> None:
                pcm: list[bytes] = []
                try:
                    async for chunk in tts.stream(settings.lab_filler, language):
                        pcm.append(chunk)
                    filler_pcm.extend(pcm)
                except Exception as e:
                    await send({"type": "error", "where": "filler", "message": str(e)[:300]})

            fetchers.append(asyncio.create_task(make_filler()))
        tasks = [asyncio.create_task(speaker()), asyncio.create_task(thinker())]
        timer = asyncio.create_task(deadline())
        tasks.append(timer)

        async def receiver() -> None:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    return
                if msg.get("bytes") is not None:
                    state["audio_s"] += len(msg["bytes"]) / 32000  # 16 kHz PCM16
                    arrivals.append((state["audio_s"], time.monotonic()))
                    stt.push(msg["bytes"])
                    continue
                event = json.loads(msg.get("text") or "{}")
                kind = event.get("type")
                if kind == "stop":
                    return
                clock = clocks.get(event.get("turn"))
                if kind == "play_start" and clock and clock.play_start is None:
                    clock.play_start = time.monotonic()
                elif kind == "idle":
                    if clock:
                        await send({"type": "timings", **clock.report()})
                        if clock.extra.get("ends_call"):
                            nonlocal_end["reason"] = "agent ended the call"
                            return
                    state["busy"] = False

        nonlocal_end = {"reason": "stop"}
        recv = asyncio.create_task(receiver())
        done, _ = await asyncio.wait([recv, timer, *tasks[:2]], return_when=asyncio.FIRST_COMPLETED)
        ended = "time limit" if timer in done else nonlocal_end["reason"]
        for task in done:
            if task.exception() and not isinstance(task.exception(), WebSocketDisconnect):
                ended = f"error: {task.exception()}"[:200]
        tasks.append(recv)
    except WebSocketDisconnect:
        ended = "disconnected"
    finally:
        for task in tasks + fetchers:
            task.cancel()
        for task in tasks + fetchers:
            with contextlib.suppress(BaseException):
                await task
        if stt is not None:
            with contextlib.suppress(Exception):
                await stt.stop()
        with contextlib.suppress(Exception):
            await tts.aclose()
        with contextlib.suppress(Exception):
            await send({"type": "ended", "reason": ended})
            await ws.close()

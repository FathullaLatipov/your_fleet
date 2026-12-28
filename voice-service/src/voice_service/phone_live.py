"""Phone test: Twilio Media Stream <-> Azure streaming STT -> Claude -> ElevenLabs (ulaw_8000).

`call-agent phone-serve` runs this behind a public https URL (PUBLIC_BASE_URL, e.g. an
ngrok tunnel); `call-agent phone-call` dials TWILIO_TEST_TO, the only number this path
ever answers for. No CRM writes, no recording.

Caller audio arrives as 8 kHz mu-law, is decoded, resampled to 16 kHz and pushed to Azure.
Each sentence Claude finishes goes to ElevenLabs as soon as it exists and comes back as
8 kHz mu-law, sent to Twilio in order. After a turn's audio a `mark` is sent; Twilio echoes
it when the caller has heard everything, which ends the turn (and its timings). If the
caller starts talking over the agent, the queued audio is dropped (`clear`).

When the model answers in the other call language (the caller switched), the call
follows: STT restarts in that language (`settings_for(language)` picks its provider and
voice) and the next sentences are spoken in its voice.

Per call, numbers only (no text) go to .cache/phone-calls.jsonl.
"""

import asyncio
import base64
import contextlib
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path

from voice_service.audio import louder_ulaw, resample, ulaw_to_pcm16
from voice_service.brain import build_brain, usage_cost_usd
from voice_service.config import Settings
from voice_service.lab_live import TurnClock, default_stt_factory
from voice_service.prompts import (
    RESUME,
    TECH_GOODBYE,
    cut_off_note,
    line_for,
    opening_line,
    repeat_line,
)
from voice_service.speech.azure_stream import Final
from voice_service.speech.guard import (
    backchannel,
    closing,
    ends_sentence,
    only_fillers,
    stray,
    unclear,
    unfinished,
    voicemail,
    words,
)
from voice_service.speech.lang import detect_language
from voice_service.speech.pronounce import for_tts
from voice_service.speech.voicelab_utterance import STILL_TALKING

CALL_LOG = Path(".cache/phone-calls.jsonl")
BARGE_IN_CHARS = 8  # a partial transcript this long while the agent speaks = interruption
SEND_BYTES = 1600  # 200 ms of mu-law per media message
# The agent may hang up only after the caller has spoken this many times (an opt-out
# always ends the call). A test call ended after one "ha, bo'ladi", 29 s in.
MIN_CALLER_TURNS = 3
END = object()
# Said when the model is slow to answer (PHONE_FILLER_MS), so the caller doesn't sit in
# silence and say "alo". Not "Ha." / "Xo'p.": those sounded like agreeing to things.
FILLERS = {
    "uz": ("Bir soniya.", "Hozir aytaman."),
    "en": ("One moment.", "Just a second."),
}


def default_tts_factory(settings: Settings):
    from voice_service.speech.phone_voice import phone_tts

    return phone_tts(settings)


class PhoneCall:
    """One Twilio Media Stream. `handle(msg)` takes each Twilio event (already parsed)."""

    def __init__(
        self,
        settings: Settings,
        send: Callable[[dict], Awaitable[None]],
        hang_up: Callable[[], Awaitable[None]] | None = None,
        stt_factory=default_stt_factory,
        tts_factory=None,
        brain=None,
        lead_name: str | None = None,
        settings_for: Callable[[str], Settings] | None = None,
        memory: str | None = None,
        follow_up: bool = False,
        today: str | None = None,
        recording_notice: bool = True,
        greeting: str | None = None,
    ) -> None:
        self.settings = settings
        self.language = settings.language
        self._send = send
        self._hang_up = hang_up
        self._stt_factory = stt_factory
        self._tts_factory = tts_factory or default_tts_factory
        self._tts = self._tts_factory(settings)
        self._old_tts: list = []
        self._settings_for = settings_for
        self.language_switches: list[str] = []
        self._fillers: dict[tuple[str, str], bytes] = {}  # (language, text) -> audio
        self.fillers_played = 0
        self._brain = brain or build_brain(settings, memory=memory, today=today)
        self.follow_up = follow_up
        self.recording_notice = recording_notice
        # A caller supplied first line (e.g. the shop profile's opening_line). None: the
        # default company greeting is used, as the board-call path does.
        self._greeting = greeting
        self.stream_sid = ""
        self.call_sid = ""
        self.clocks: dict[int, TurnClock] = {}
        self.turn = 0
        self.busy = True  # the greeting plays first
        self.speaking_turn: int | None = None
        self.repeats = 0
        self.tts_chars = 0
        self.claude_usd = 0.0
        self.barge_ins = 0
        self.lead_name = lead_name
        # What was said (for the call record) and the agent's tool calls (the outcome).
        self.transcript: list[dict] = []
        self.actions: list[dict] = []
        self.ended = ""
        self.voicemail = False  # an answering machine picked up: hung up, no message left
        self.error = ""  # why the agent could not go on (model failure), for the call record
        self.started_at = time.monotonic()
        self._stt = None
        self._finals: asyncio.Queue[Final] = asyncio.Queue()
        self._speech: asyncio.Queue = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._fetchers: list[asyncio.Task] = []
        self._audio_s = 0.0
        self._arrivals: deque[tuple[float, float]] = deque(maxlen=3000)
        self._dropped_turn: int | None = None  # barge-in: skip the rest of this turn's audio
        self._heard_at = 0.0  # last partial transcript: the caller is talking
        self._stt_punctuates = False  # seen a final end in a full stop on this call
        self._cut_off = False  # the caller stopped the agent mid-reply; the model is told
        self._idle = True  # the thinker is waiting for words, not answering any
        self._partial = ""  # caller words heard since the last final
        # Caller words that never reached the model (STT lost them, taken for the room,
        # only asked to be repeated, the model failed). Latched for the call: a later
        # answer does not mean the model saw them.
        self._unanswered = False
        # The call ended with caller words not yet answered (maybe a refusal to be
        # recorded): the recording is not kept (app._should_keep_recording).
        self.unheard = False

    # -- Twilio events -------------------------------------------------------------

    async def handle(self, msg: dict) -> bool:
        """Returns False when the stream is over."""
        event = msg.get("event")
        if event == "start":
            await self._start(msg["start"])
        elif event == "media" and self._stt is not None:
            if msg["media"].get("track", "inbound") != "inbound":
                return True
            ulaw = base64.b64decode(msg["media"]["payload"])
            pcm8 = ulaw_to_pcm16(ulaw)
            self._audio_s += len(pcm8) / 8000
            self._arrivals.append((self._audio_s, time.monotonic()))
            self._stt.push(resample(pcm8, 8000, 16000).astype("<i2").tobytes())
        elif event == "mark":
            await self._on_mark(msg.get("mark", {}).get("name", ""))
        elif event == "stop":
            self.ended = self.ended or "caller hung up"
            return False
        return True

    async def _start(self, start: dict) -> None:
        self.stream_sid = start.get("streamSid", "")
        self.call_sid = start.get("callSid", "")
        self._stt = self._new_stt()
        await self._stt.start()
        line = self._greeting or opening_line(
            self.settings.company_name,
            self.lead_name,
            self.language,
            self.follow_up,
            self.recording_notice,
        )
        self.transcript.append({"who": "agent", "text": line})
        self._brain.start(line)
        self.clocks[0] = TurnClock(0, final_at=time.monotonic())
        self._tasks = [
            asyncio.create_task(self._speaker()),
            asyncio.create_task(self._thinker()),
            asyncio.create_task(self._deadline()),
        ]
        await self._say(0, line)
        await self._speech.put((0, END))
        self._prepare_fillers()

    def _prepare_fillers(self) -> None:
        """Synthesized once per language and voice, in the background."""
        if not self.settings.phone_filler_ms:
            return
        language, tts = self.language, self._tts

        async def make(text: str) -> None:
            with contextlib.suppress(Exception):
                audio = b"".join([c async for c in tts.stream(text, language)])
                self._fillers[(language, text)] = louder_ulaw(audio, self.settings.phone_voice_gain)

        for text in FILLERS.get(language, ()):
            self._fetchers.append(asyncio.create_task(make(text)))

    async def _filler(self, turn: int) -> None:
        await asyncio.sleep(self.settings.phone_filler_ms / 1000)
        clock = self.clocks.get(turn)
        if not clock or clock.first_sentence is not None or turn != self.turn:
            return
        previous = self.clocks.get(turn - 1)
        if previous and previous.extra.get("filler"):  # never two in a row
            return
        options = FILLERS.get(self.language, ())
        if not options:
            return
        text = options[self.fillers_played % len(options)]
        audio = self._fillers.get((self.language, text))
        if not audio:
            return
        self.fillers_played += 1
        clock.extra["filler"] = text
        chunks: asyncio.Queue = asyncio.Queue()
        chunks.put_nowait(audio)
        chunks.put_nowait(None)
        await self._speech.put((turn, chunks))

    def _new_stt(self):
        loop = asyncio.get_running_loop()
        return self._stt_factory(
            self.settings,
            self.language,
            self._on_final,
            self._on_partial,
            lambda m: loop.create_task(self._stt_failed(m)),
            None,
            self.settings.phone_silence_ms,
        )

    async def _stt_failed(self, message: str) -> None:
        """A caller's words were lost (VoiceLab gave up after its retries): ask them to
        say it again rather than leave them in silence. Azure reports other things
        here (cancellations), which are only logged."""
        await self._log_error("stt", message)
        self._unanswered = True  # whatever was said meanwhile may be gone
        if not message.startswith("VoiceLab STT") or self.busy:
            return
        self.busy = True
        self.turn += 1
        turn = self.turn
        self.clocks[turn] = TurnClock(turn, final_at=time.monotonic())
        self.clocks[turn].first_text = time.monotonic()
        again = repeat_line(self.language, self.repeats)
        self.repeats += 1
        self.transcript.append({"who": "agent", "text": again})
        await self._say(turn, again)
        await self._speech.put((turn, END))

    async def _switch_language(self, language: str) -> None:
        """The caller moved to `language`: listen and speak in it from now on."""
        self.language = language
        self.language_switches.append(language)
        self.settings = self._settings_for(language)
        self._old_tts.append(self._tts)
        self._tts = self._tts_factory(self.settings)
        old, new = self._stt, self._new_stt()
        try:
            await new.start()
        except Exception as e:  # keep listening the old way rather than go deaf
            await self._log_error("stt", f"switch to {language}: {e}")
            return
        self._stt = new
        self._prepare_fillers()
        if old is not None:
            with contextlib.suppress(Exception):
                await old.stop()

    async def _on_mark(self, name: str) -> None:
        if not name.startswith("turn-"):
            return
        turn = int(name.removeprefix("turn-"))
        clock = self.clocks.get(turn)
        if clock and turn == self.speaking_turn:
            self.speaking_turn = None
        if turn == self.turn:
            self.busy = False
            if clock and clock.extra.get("ends_call"):
                self.ended = "agent ended the call"
                await self._end()

    def _on_final(self, final: Final) -> None:
        final.arrived = time.monotonic()  # for the turn's stt_ms / wait_ms
        self._partial = ""
        self._finals.put_nowait(final)

    def _on_partial(self, text: str) -> None:
        self._heard_at = time.monotonic()
        self._partial = text
        talking = text == STILL_TALKING or len(text.strip()) >= BARGE_IN_CHARS
        if self.speaking_turn is not None and talking:
            asyncio.get_running_loop().create_task(self._barge_in())

    async def _barge_in(self) -> None:
        turn = self.speaking_turn
        if turn is None:
            return
        if self.clocks[turn].extra.get("ends_call"):
            return  # never cut the agent's goodbye: the hang-up follows its mark
        self.speaking_turn = None
        self._dropped_turn = turn
        self._cut_off = True
        self.barge_ins += 1
        self.clocks[turn].extra["interrupted"] = True
        if self.transcript and self.transcript[-1]["who"] == "agent":
            self.transcript[-1]["interrupted"] = True  # shown on the board
        await self._send({"event": "clear", "streamSid": self.stream_sid})

    def _background(self, final: Final, over_agent: bool) -> bool:
        """Quieter than the caller usually is: someone beside them, not them. Over the
        agent at PHONE_BARGE_IN_LEVEL, otherwise at 60% of it (a caller who lowers
        their voice while the agent is quiet still gets an answer)."""
        limit = self.settings.phone_barge_in_level * (1.0 if over_agent else 0.6)
        return bool(limit) and final.level is not None and final.level < limit

    def _last_agent_line(self) -> str:
        return next((t["text"] for t in reversed(self.transcript) if t["who"] == "agent"), "")

    async def _resume(self) -> None:
        """The agent stopped for someone who wasn't the caller: say its line again."""
        line = self._last_agent_line()
        self._cut_off = False
        if not line:
            return
        self.busy = True
        self.turn += 1
        turn = self.turn
        self.clocks[turn] = TurnClock(turn, final_at=time.monotonic())
        self.clocks[turn].first_text = time.monotonic()
        self.clocks[turn].extra["resumed"] = True
        again = f"{line_for(RESUME, self.language)} {line}"
        self.transcript.append({"who": "agent", "text": again})
        await self._say(turn, again)
        await self._speech.put((turn, END))

    # -- the agent -------------------------------------------------------------------

    def _wall_time(self, audio_s: float) -> float | None:
        for at, wall in self._arrivals:
            if at >= audio_s:
                return wall
        return self._arrivals[-1][1] if self._arrivals else None

    async def _thinker(self) -> None:
        while True:
            self._idle = True
            final = await self._finals.get()
            self._idle = False
            if voicemail(final.text):
                # Talking to a machine leaves our pitch on someone's voicemail and costs
                # minutes: hang up at once, the lead counts as not answered.
                self.transcript.append({"who": "caller", "text": final.text, "voicemail": True})
                self.voicemail = True
                self.ended = "voicemail"
                self._idle = True  # a machine: nothing left to answer
                await self._end()
                continue
            over_agent = self.busy and self.speaking_turn is not None
            if self._background(final, over_agent):
                # Someone near the caller, not the caller: not answered. If it already
                # stopped the agent, the agent picks its line up again.
                self.transcript.append(
                    {"who": "caller", "text": final.text, "ignored": True, "background": True}
                )
                if words(final.text) and not closing(final.text):
                    self._unanswered = True
                if self._cut_off and not over_agent:
                    await self._resume()
                continue
            ending = self.clocks.get(self.turn)
            if self.busy and ending is not None and ending.extra.get("ends_call"):
                if closing(final.text):
                    # "Goodbye." over the agent's goodbye must not start a new turn, or
                    # the hang-up after the goodbye never comes (test call 4,
                    # 2026-12-24: three more rounds of goodbyes).
                    self.transcript.append(
                        {"who": "caller", "text": final.text, "ignored": True,
                         "over_goodbye": True}
                    )  # fmt: skip
                    continue
                # Anything else ("Wait, don't record this") is answered: the agent's
                # goodbye is cut and the call goes on, so a refusal reaches the model.
                del ending.extra["ends_call"]
                ending.extra["end_call_withdrawn"] = True
            if over_agent:
                if backchannel(final.text):
                    continue  # "ha", "xo'p" over the agent: listening, not a turn
                # Real words over the agent ("Excelda", "soat to'rtda") that were too
                # short to stop it: stop it now and answer them. Waiting for it to
                # finish left callers unheard for up to 10 s on a test call.
                await self._barge_in()
            arrived = getattr(final, "arrived", None)
            first_end = self._wall_time(final.speech_end_s)
            was_busy, self.busy = self.busy, True
            final = await self._rest_of(final)
            early = self._caller_turns() < 2 and words(final.text)
            noise = not words(final.text) or getattr(
                self._stt, "hears_greetings_in_noise", False
            )
            if self.turn and not self._cut_off and stray(final.text) and not early and noise:
                # A greeting out of nowhere mid-call is VoiceLab hearing noise. Early on
                # it is the caller answering a greeting they half heard: the model
                # greets back (system prompt) instead of the caller hearing nothing.
                # Other STTs don't invent one: "Hello?" after a shop's "Please hold" is
                # the person who picked up (2026-12-26: ignored twice, they hung up).
                self.transcript.append({"who": "caller", "text": final.text, "ignored": True})
                self.busy = was_busy
                continue
            now = time.monotonic()
            self.turn += 1
            turn = self.turn
            end = self._wall_time(final.speech_end_s)
            clock = self.clocks[turn] = TurnClock(
                turn, speech_end=None if end is None else min(now, end), final_at=now
            )
            if arrived is not None:  # where the time before the model went
                if first_end is not None:
                    clock.extra["stt_ms"] = round((arrived - first_end) * 1000)
                clock.extra["wait_ms"] = round((now - arrived) * 1000)
            self.transcript.append({"who": "caller", "text": final.text})
            if unclear(final.text, self.language):
                if not closing(final.text):
                    self._unanswered = True  # the model never sees these words
                clock.first_text = time.monotonic()
                again = repeat_line(self.language, self.repeats)
                self.transcript.append({"who": "agent", "text": again})
                await self._say(turn, again)
                self.repeats += 1
            else:
                if self.settings.phone_filler_ms:
                    self._fetchers.append(asyncio.create_task(self._filler(turn)))

                def first_text(clock=clock) -> None:
                    clock.first_text = time.monotonic()

                heard = final.text
                if self._cut_off:  # the model believes the caller heard all of its reply
                    heard += cut_off_note(self._last_agent_line())
                    self._cut_off = False
                try:
                    result = await self._brain.reply(
                        heard,
                        on_sentence=lambda s, turn=turn: self._say(turn, s),
                        on_first_text=first_text,
                    )
                except Exception as e:  # never go silent on the caller
                    self._unanswered = True
                    self.error = f"Claude: {e}"[:300]
                    await self._log_error("llm", str(e))
                    bye = line_for(TECH_GOODBYE, self.language)
                    self.transcript.append({"who": "agent", "text": bye})
                    await self._say(turn, bye)
                    clock.extra["ends_call"] = True
                    await self._speech.put((turn, END))
                    continue
                said = {"who": "agent", "text": result.text}
                if clock.extra.get("interrupted"):
                    said["interrupted"] = True
                self.transcript.append(said)
                self.actions.extend({"name": a.name, "input": a.input} for a in result.actions)
                if result.usage:
                    cost = usage_cost_usd(self.settings.active_llm_model, result.usage) or 0.0
                    self.claude_usd += cost
                    clock.extra["claude_usd"] = round(cost, 5)
                # transfer_to_human does not hang up: there is no live transfer, a
                # manager calls back; the agent agrees a time and says goodbye itself.
                if result.ends_call:
                    opted_out = any(a.name == "record_opt_out" for a in result.actions)
                    if opted_out or self._caller_turns() >= MIN_CALLER_TURNS:
                        clock.extra["ends_call"] = True
                    else:  # the model wrapped up too early: the caller hangs up, not us
                        clock.extra["end_call_ignored"] = True
            await self._speech.put((turn, END))

    def _caller_turns(self) -> int:
        return sum(1 for t in self.transcript if t["who"] == "caller" and not t.get("ignored"))

    async def _rest_of(self, final: Final) -> Final:
        """A caller who paused mid-sentence ("Ha, savolim shundan iboratki,") is not done,
        nor one who has only said "So, yeah." so far.

        Later finals are joined to this one until the sentence ends, or the caller has
        been quiet for `phone_unfinished_hold_ms` (waiting longer, up to three times
        that, while their words are still being heard). Answering every pause made the
        agent talk over callers who were only drawing breath.
        """
        hold = self.settings.phone_unfinished_hold_ms / 1000
        limit = time.monotonic() + 3 * hold
        self._stt_punctuates = self._stt_punctuates or ends_sentence(final.text)
        while hold and (
            unfinished(final.text, self._stt_punctuates) or only_fillers(final.text)
        ):
            try:
                more = await asyncio.wait_for(self._finals.get(), hold)
            except TimeoutError:
                now = time.monotonic()
                if now - self._heard_at < hold and now < limit:
                    continue  # still talking: the rest is on its way
                break
            self._stt_punctuates = self._stt_punctuates or ends_sentence(more.text)
            levels = [x for x in (final.level, more.level) if x is not None]
            final = Final(
                f"{final.text} {more.text}",
                final.speech_start_s,
                more.speech_end_s,
                max(levels) if levels else None,
            )
        return final

    async def _say(self, turn: int, sentence: str) -> None:
        clock = self.clocks[turn]
        if turn and self._settings_for:
            spoken = detect_language(sentence)
            if spoken and spoken != self.language:
                await self._switch_language(spoken)
        if clock.first_sentence is None:
            clock.first_sentence = time.monotonic()
        text = for_tts(sentence, self.language)
        self.tts_chars += len(text)
        chunks: asyncio.Queue = asyncio.Queue()
        self._fetchers.append(asyncio.create_task(self._fetch(turn, text, chunks)))
        await self._speech.put((turn, chunks))

    async def _fetch(self, turn: int, text: str, out: asyncio.Queue) -> None:
        """Synthesized while earlier sentences still play."""
        try:
            async for chunk in self._tts.stream(text, self.language):
                clock = self.clocks.get(turn)
                if clock and clock.first_audio is None:
                    clock.first_audio = time.monotonic()
                await out.put(louder_ulaw(chunk, self.settings.phone_voice_gain))
            await out.put(None)
        except Exception as e:
            await out.put(e)

    async def _speaker(self) -> None:
        while True:
            turn, item = await self._speech.get()
            if item is END:
                if self._dropped_turn != turn:
                    await self._send(
                        {
                            "event": "mark",
                            "streamSid": self.stream_sid,
                            "mark": {"name": f"turn-{turn}"},
                        }
                    )
                else:  # interrupted: nothing left to hear, the turn is over now
                    await self._on_mark(f"turn-{turn}")
                continue
            pending = b""
            while (chunk := await item.get()) is not None:
                if isinstance(chunk, Exception):
                    await self._log_error("tts", str(chunk))
                    break
                if self._dropped_turn == turn:
                    continue
                self.speaking_turn = turn
                clock = self.clocks.get(turn)
                if clock and clock.play_start is None:
                    clock.play_start = time.monotonic()  # sent to Twilio
                pending += chunk
                while len(pending) >= SEND_BYTES:
                    await self._media(pending[:SEND_BYTES])
                    pending = pending[SEND_BYTES:]
            if pending and self._dropped_turn != turn:
                await self._media(pending)

    async def _media(self, ulaw: bytes) -> None:
        await self._send(
            {
                "event": "media",
                "streamSid": self.stream_sid,
                "media": {"payload": base64.b64encode(ulaw).decode()},
            }
        )

    async def _deadline(self) -> None:
        await asyncio.sleep(self.settings.phone_max_call_s)
        self.ended = "time limit"
        await self._end()

    async def _end(self) -> None:
        if self._hang_up:
            with contextlib.suppress(Exception):
                await self._hang_up()

    async def _log_error(self, where: str, message: str) -> None:
        self.clocks.setdefault(self.turn, TurnClock(self.turn)).extra.setdefault(
            "errors", []
        ).append(f"{where}: {message[:200]}")

    # -- shutdown ------------------------------------------------------------------------

    def _words_unanswered(self) -> bool:
        """At the end of the call: caller words the model has not answered (a reply in
        flight, finals queued, words heard but not yet transcribed, or words that never
        reached it). Their answer, maybe a "declined", will never come. Goodbyes don't
        count."""
        pending = [self._partial] if self._partial else []
        while not self._finals.empty():
            pending.append(self._finals.get_nowait().text)
        return self._unanswered or not self._idle or any(
            text == STILL_TALKING or (words(text) and not closing(text)) for text in pending
        )

    def report(self) -> dict:
        return {
            "at": time.time(),
            "call_sid": self.call_sid,
            "language": self.language,
            "voice_id": getattr(self._tts, "voice_id", None),
            "seconds": round(time.monotonic() - self.started_at, 1),
            "ended": self.ended or "stream closed",
            "turns": [c.report() for _, c in sorted(self.clocks.items())],
            "tts_chars": self.tts_chars,
            "claude_usd": round(self.claude_usd, 4),
            "barge_ins": self.barge_ins,
            "stt": type(self._stt).__name__ if self._stt is not None else None,
            "language_switches": self.language_switches,
            "fillers": self.fillers_played,
            "error": self.error or None,
            "unheard": self.unheard,
        }

    async def close(self) -> dict:
        self.unheard = self._words_unanswered()
        for task in self._tasks + self._fetchers:
            task.cancel()
        for task in self._tasks + self._fetchers:
            with contextlib.suppress(BaseException):
                await task
        if self._stt is not None:
            with contextlib.suppress(Exception):
                await self._stt.stop()
        for tts in [self._tts, *self._old_tts]:
            with contextlib.suppress(Exception):
                await tts.aclose()
        report = self.report()
        with contextlib.suppress(OSError):
            CALL_LOG.parent.mkdir(parents=True, exist_ok=True)
            with CALL_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(report) + "\n")
        return report


def silence_ulaw(seconds: float) -> bytes:
    """Mu-law silence (0xFF), for tests and simulations."""
    return b"\xff" * int(8000 * seconds)

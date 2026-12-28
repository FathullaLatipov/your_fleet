"""PhoneCall conversation behaviour, driven directly with the fake harness (no Twilio app,
no network, no paid API)."""

import asyncio
from types import SimpleNamespace

import pytest

import voice_service.phone_live as phone_live
from tests.harness import DirectCall, FakeStream, FakeTTS, VoicemailStream
from voice_service.phone_live import PhoneCall, silence_ulaw
from voice_service.speech.azure_stream import Final


@pytest.fixture
def phone(settings, tmp_path, monkeypatch):
    """Settings with the call log redirected and the fakes' class state reset."""
    monkeypatch.setattr(phone_live, "CALL_LOG", tmp_path / "calls.jsonl")
    FakeStream.instances, FakeTTS.texts = [], []
    return settings


async def test_simulated_call_greets_answers_marks_and_reports(phone):
    async with DirectCall(phone) as call:
        await call.start(voice="Rina")
        audio = []
        greet = await call.until("mark", audio)
        assert greet[-1]["mark"]["name"] == "turn-0" and len(b"".join(audio)) == 8000
        assert all(e["streamSid"] == "MZ1" for e in greet)
        await call.mark("turn-0")

        await call.audio(silence_ulaw(1.0))  # 1 s of caller audio -> a final
        reply = await call.until("mark")
        assert reply[-1]["mark"]["name"] == "turn-1"
        assert not any(e["event"] == "clear" for e in reply)  # agent was quiet: no barge-in
        await call.mark("turn-1")
        row = await call.stop()
    assert row["call_sid"] == "CA1" and row["ended"] == "caller hung up"
    assert row["turns"][1]["play_start_ms"] is not None and row["tts_chars"] > 0
    assert FakeStream.instances[0].stopped


async def test_caller_talking_over_the_agent_clears_its_audio(phone):
    async with DirectCall(phone) as call:
        await call.start()
        await call.until("mark")  # greeting sent, not yet heard (no mark echoed)
        await call.audio(silence_ulaw(0.5))  # partial while the agent speaks
        assert (await call.until("clear"))[-1]["streamSid"] == "MZ1"
        row = await call.stop()
    assert row["barge_ins"] == 1


class EnglishBrain:
    """Answers in English, as the model does once the caller switches."""

    def start(self, line):
        pass

    async def reply(self, text, on_sentence, on_first_text):
        on_first_text()
        line = "Great, thanks. How many trucks do you run right now?"
        await on_sentence(line)
        return SimpleNamespace(
            text=line, actions=[], usage=None, ends_call=False, wants_human=False
        )


async def test_call_follows_the_caller_into_english(phone):
    phone.elevenlabs_voices = {"Rina": "uz-voice", "Chrissy": "en-voice"}
    phone.elevenlabs_default_voice = {"uz": "Rina", "en": "Chrissy"}
    async with DirectCall(phone, brain=EnglishBrain()) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        await call.until("mark")
        row = await call.stop()
    assert row["language"] == "en" and row["language_switches"] == ["en"]
    assert row["voice_id"] == "en-voice"
    assert [s.language for s in FakeStream.instances] == ["uz", "en"]
    assert FakeStream.instances[0].stopped


class SlowBrain(EnglishBrain):
    async def reply(self, text, on_sentence, on_first_text):
        await asyncio.sleep(0.4)
        on_first_text()
        line = "Bizda o'n beshta trak bor ekan, tushunarli."
        await on_sentence(line)
        return SimpleNamespace(
            text=line, actions=[], usage=None, ends_call=False, wants_human=False
        )


async def test_slow_reply_is_preceded_by_a_short_filler(phone):
    phone.phone_filler_ms = 100  # SlowBrain answers after 0.4 s
    async with DirectCall(phone, brain=SlowBrain()) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        await call.until("mark")
        row = await call.stop()
    assert row["fillers"] == 1 and row["turns"][1]["filler"] == "Bir soniya."
    assert row["language_switches"] == []


class BrokeBrain(EnglishBrain):
    async def reply(self, text, on_sentence, on_first_text):
        raise RuntimeError("Your credit balance is too low")


async def test_model_failure_ends_the_call_politely(phone):
    async with DirectCall(phone, brain=BrokeBrain()) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        await call.until("mark")
        await call.mark("turn-1")
        row = await call.stop()
    assert "credit balance" in row["error"]
    assert any("texnik nosozlik" in t for t in FakeTTS.texts)
    assert row["ended"] == "agent ended the call"


class LostStream(FakeStream):
    """VoiceLab gave up on the caller's words."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 32000 <= self.pushed:
            self.on_error("VoiceLab STT: overloaded STT is busy")


async def test_lost_words_make_the_agent_ask_again(phone):
    async with DirectCall(phone, stt=LostStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        await call.stop()
    assert "Kechirasiz, yaxshi eshitmadim" in FakeTTS.texts[-1]


class PausingStream(FakeStream):
    """The caller stops after a comma, then finishes the sentence."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final("Ha, savolim shundan iboratki,", 0.1, 0.4))
        if before < 32000 <= self.pushed:
            self.on_final(Final("narxi qancha?", 0.6, 0.9))


class HeardBrain(EnglishBrain):
    """Answers in Uzbek and remembers what it was asked; `actions` ride on every reply."""

    def __init__(self, actions=()):
        self.heard, self.actions = [], list(actions)

    async def reply(self, text, on_sentence, on_first_text):
        self.heard.append(text)
        on_first_text()
        line = "Menejerimiz sizga o'zi qo'ng'iroq qiladi, qachon qulay?"
        await on_sentence(line)
        names = {a.name for a in self.actions}
        return SimpleNamespace(
            text=line,
            actions=self.actions,
            usage=None,
            ends_call=bool(names & {"end_call", "record_opt_out"}),
            wants_human="transfer_to_human" in names,
        )


async def test_a_caller_who_pauses_mid_sentence_is_answered_once(phone):
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=PausingStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(0.5))  # "...iboratki," then a pause
        await call.audio(silence_ulaw(0.5))  # "narxi qancha?"
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        await call.stop()
    assert brain.heard == ["Ha, savolim shundan iboratki, narxi qancha?"]


class FillerStream(PausingStream):
    """A shop hand who says "So, yeah." and only then gets to the answer."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final("So, yeah.", 0.1, 0.4))
        if before < 32000 <= self.pushed:
            self.on_final(Final("It will take around two days.", 0.6, 0.9))


async def test_a_filler_on_its_own_waits_for_the_answer(phone):
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=FillerStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(0.5))  # "So, yeah." then a pause
        await call.audio(silence_ulaw(0.5))  # the answer
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        await call.stop()
    assert brain.heard == ["So, yeah. It will take around two days."]


async def test_the_phone_stt_waits_longer_for_the_end_of_a_turn(phone):
    # 0.6 s cut a hesitant shop hand into pieces the agent answered one by one.
    async with DirectCall(phone, brain=HeardBrain()) as call:
        await call.start()
        await call.until("mark")
        await call.stop()
    assert phone.phone_silence_ms == 1200
    assert FakeStream.instances[-1].silence_ms == phone.phone_silence_ms


class QueueStream(PausingStream):
    """The shop's phone system speaks first, then a person picks up (Saturday 22:03)."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        for at, text in (
            (16000, "This call is being recorded."),
            (32000, "Please hold while I try to connect you."),
            (48000, "Hello?"),
        ):
            if before < at <= self.pushed:
                self.on_final(Final(text, 0.1, 0.9))


async def test_a_person_saying_hello_after_the_phone_system_is_answered(phone):
    # The mid-call greeting filter is for VoiceLab, which hears greetings in noise. With
    # this STT a "Hello?" after two phone-system lines was a person, who got silence
    # twice and hung up.
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=QueueStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        for turn in (1, 2, 3):
            await call.audio(silence_ulaw(0.5))
            assert (await call.until("mark"))[-1]["mark"]["name"] == f"turn-{turn}"
            await call.mark(f"turn-{turn}")
        await call.stop()
    assert brain.heard[-1] == "Hello?"


class GoodbyeStream(PausingStream):
    """Three answers, then the shop says "Goodbye." over the agent's own goodbye."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        for at, text in (
            (16000, "Hi, Joe's Truck Repair."),
            (32000, "About 400 dollars."),
            (48000, "Tomorrow at nine."),
            (64000, "Goodbye."),
        ):
            if before < at <= self.pushed:
                self.on_final(Final(text, 0.1, 0.9))


async def test_the_agent_hangs_up_after_its_goodbye_even_if_the_shop_says_bye_over_it(phone):
    # Test call 4 (2026-12-24): the shop's "Goodbye." started a new turn, so the agent's
    # hang-up after its goodbye never came and they said goodbye three more times.
    from voice_service.brain import Action

    phone.phone_filler_ms = 0
    brain = HeardBrain([Action("end_call", {"reason": "done"})])
    async with DirectCall(phone, brain=brain, stt=GoodbyeStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        for turn in (1, 2, 3):
            await call.audio(silence_ulaw(0.5))
            assert (await call.until("mark"))[-1]["mark"]["name"] == f"turn-{turn}"
            if turn < 3:
                await call.mark(f"turn-{turn}")
        await call.audio(silence_ulaw(0.5))  # "Goodbye." while the goodbye plays
        await asyncio.sleep(0.1)
        assert not call.hung_up  # the agent's goodbye is still playing
        await call.mark("turn-3")  # ...and now it has been heard
        row = await call.stop()
    assert call.hung_up == [True]
    assert len(brain.heard) == 3  # the shop's "Goodbye." got no reply of its own
    assert row["barge_ins"] == 0


class RefusalOverGoodbyeStream(GoodbyeStream):
    """Three answers, then a refusal spoken over the agent's goodbye."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        for at, text in (
            (16000, "Hi, Joe's Truck Repair."),
            (32000, "About 400 dollars."),
            (48000, "Tomorrow at nine."),
            (64000, "Wait, please don't record this."),
        ):
            if before < at <= self.pushed:
                self.on_final(Final(text, 0.1, 0.9))


async def test_words_over_the_goodbye_that_need_an_answer_reach_the_model(phone):
    # Only closings are dropped over the goodbye: a refusal to be recorded must reach
    # the model, or it never sets "declined" and the recording is kept.
    from voice_service.brain import Action

    phone.phone_filler_ms = 0
    brain = HeardBrain([Action("end_call", {"reason": "done"})])
    async with DirectCall(phone, brain=brain, stt=RefusalOverGoodbyeStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        for turn in (1, 2, 3):
            await call.audio(silence_ulaw(0.5))
            assert (await call.until("mark"))[-1]["mark"]["name"] == f"turn-{turn}"
            if turn < 3:
                await call.mark(f"turn-{turn}")
        await call.audio(silence_ulaw(0.5))  # the refusal, over the goodbye
        reply = await call.until("mark")
        assert reply[0]["event"] == "clear" and reply[-1]["mark"]["name"] == "turn-4"
        await call.mark("turn-3")  # the cut goodbye's late mark ends nothing
        assert not call.hung_up
        await call.mark("turn-4")
        row = await call.stop()
    # ...with the usual note that its goodbye was cut off
    assert brain.heard[-1].startswith("Wait, please don't record this.\n")
    assert call.hung_up == [True]
    assert row["turns"][3].get("end_call_withdrawn") is True


class StuckBrain(HeardBrain):
    """Still thinking when the call ends."""

    async def reply(self, text, on_sentence, on_first_text):
        self.heard.append(text)
        await asyncio.Event().wait()


async def test_speech_still_being_answered_when_the_call_ends_is_flagged(phone):
    # The answer to it (maybe a "declined") will never come: the recording must not be
    # kept on a consent decision that was never made.
    phone.phone_filler_ms = 0
    async with DirectCall(phone, brain=StuckBrain(), stt=FakeStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        await asyncio.sleep(0.1)
        row = await call.stop()
    assert row["unheard"] is True


async def test_words_not_yet_transcribed_when_the_call_ends_are_flagged(phone):
    phone.phone_filler_ms = 0
    async with DirectCall(phone, brain=HeardBrain(), stt=FakeStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(0.5))  # a partial ("Bizda o'n beshta"), no final yet
        await asyncio.sleep(0.05)
        row = await call.stop()
    assert row["unheard"] is True


class FailingBrain(HeardBrain):
    async def reply(self, text, on_sentence, on_first_text):
        self.heard.append(text)
        raise RuntimeError("overloaded")


class RepeatLoopStream(FakeStream):
    """A refusal that reads like an STT repeat loop, so the agent asks to repeat it."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final("Don't record. Don't record. Don't record.", 0.1, 0.9))


class QuietStream(FakeStream):
    """Words at a quarter of the caller's level: taken for someone beside them."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final("Please don't record me", 0.1, 0.9, level=0.25))


class DeafStream(FakeStream):
    """The STT loses the caller's words, then (on the second push) hears again."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 8000 <= self.pushed:
            self.on_error("STT: connection closed")
        if before < 24000 <= self.pushed:
            self.on_final(Final("About 400 dollars.", 0.6, 0.9))


async def _ends_after_one_utterance(phone, brain, stt, seconds=0.5):
    phone.phone_filler_ms = 0
    async with DirectCall(phone, brain=brain, stt=stt) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(seconds))
        await asyncio.sleep(0.1)
        return await call.stop()


class NoNoNoStream(FakeStream):
    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final("No. No. No.", 0.1, 0.9))


async def test_a_refusal_read_as_an_stt_repeat_loop_is_unheard(phone):
    brain = HeardBrain()
    row = await _ends_after_one_utterance(phone, brain, NoNoNoStream)
    assert brain.heard == [] and row["unheard"] is True


async def test_words_the_model_failed_to_answer_are_unheard(phone):
    row = await _ends_after_one_utterance(phone, FailingBrain(), FakeStream, 1.0)
    assert row["error"] and row["unheard"] is True


async def test_words_only_asked_to_be_repeated_are_unheard(phone):
    brain = HeardBrain()
    row = await _ends_after_one_utterance(phone, brain, RepeatLoopStream)
    assert brain.heard == [] and row["unheard"] is True


async def test_words_taken_for_the_room_are_unheard(phone):
    brain = HeardBrain()
    row = await _ends_after_one_utterance(phone, brain, QuietStream)
    assert brain.heard == [] and row["unheard"] is True


async def test_lost_stt_words_stay_unheard_even_after_the_shop_is_answered_again(phone):
    # A later answer does not mean the model saw the lost words (they may have been a
    # refusal), so the loss is latched for the call.
    brain = HeardBrain()
    row = await _ends_after_one_utterance(phone, brain, DeafStream, 0.25)
    assert row["unheard"] is True
    FakeStream.instances = []
    brain = HeardBrain()
    phone.phone_filler_ms = 0
    async with DirectCall(phone, brain=brain, stt=DeafStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(0.25))  # words lost
        await call.audio(silence_ulaw(0.5))  # heard again, and answered
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        await call.mark("turn-1")
        row = await call.stop()
    assert brain.heard == ["About 400 dollars."] and row["unheard"] is True


class LossMidReplyBrain(HeardBrain):
    """The STT reports a loss while this brain is still answering."""

    def __init__(self, during):
        super().__init__()
        self.during = during

    async def reply(self, text, on_sentence, on_first_text):
        self.during()
        await asyncio.sleep(0)
        return await super().reply(text, on_sentence, on_first_text)


async def test_a_loss_reported_while_the_model_answers_stays_unheard(phone):
    phone.phone_filler_ms = 0

    def stt_breaks():
        FakeStream.instances[-1].on_error("STT: connection closed")

    async with DirectCall(phone, brain=LossMidReplyBrain(stt_breaks), stt=FakeStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        await call.mark("turn-1")
        row = await call.stop()
    assert row["unheard"] is True


async def test_an_answered_call_has_nothing_unheard(phone):
    phone.phone_filler_ms = 0
    async with DirectCall(phone, brain=HeardBrain(), stt=FakeStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        await call.mark("turn-1")
        row = await call.stop()
    assert row["unheard"] is False


async def test_wanting_a_manager_does_not_hang_up(phone):
    from voice_service.brain import Action

    brain = HeardBrain([Action("transfer_to_human", {"reason": "menejer"})])
    async with DirectCall(phone, brain=brain) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        await call.until("mark")
        await call.mark("turn-1")
        row = await call.stop()
    assert not call.hung_up and row["ended"] == "caller hung up"


class InterruptingStream(FakeStream):
    """VoiceLab-like: no text partials, only "still talking", then the caller's words."""

    def push(self, pcm):
        from voice_service.speech.voicelab_utterance import STILL_TALKING

        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_partial(STILL_TALKING)
        if before < 32000 <= self.pushed:
            self.on_final(Final("To'xtang, narxi qancha?", 0.1, 0.9))


async def test_caller_talking_over_the_agent_stops_it_and_is_answered(phone):
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=InterruptingStream) as call:
        await call.start()
        await call.until("mark")  # greeting sent, still playing (no mark echoed)
        await call.audio(silence_ulaw(0.5))  # talking over it
        assert (await call.until("clear"))[-1]["event"] == "clear"
        await call.audio(silence_ulaw(0.5))  # their words arrive
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        row = await call.stop()
    assert cut_answer(brain, "To'xtang, narxi qancha?")
    assert row["barge_ins"] == 1 and row["stt"] == "InterruptingStream"


def cut_answer(brain, words):
    """The model heard `words` once, with a note quoting the greeting it was cut off in."""
    [heard] = brain.heard
    return heard.startswith(words) and "Bo'lingan gaping" in heard and "Assalomu" in heard


class BesideStream(FakeStream):
    """Someone beside the caller talks over the agent, at a quarter of the caller's level."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final("Ukam, choy olib kel", 0.1, 0.9, level=0.25))


async def test_someone_beside_the_caller_neither_stops_nor_steers_the_agent(phone):
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=BesideStream) as call:
        await call.start()
        await call.until("mark")  # greeting playing
        await call.audio(silence_ulaw(0.5))  # the room talks
        await call.mark("turn-0")
        row = await call.stop()
    assert brain.heard == []  # not answered
    assert row["barge_ins"] == 0  # and the greeting was not cut


async def test_a_cut_line_is_said_again_when_it_was_only_the_room(settings):
    async def send(event):
        pass

    phone = PhoneCall(
        settings, send, stt_factory=FakeStream, tts_factory=FakeTTS, brain=HeardBrain()
    )
    phone.transcript = [{"who": "agent", "text": "Nechta trakingiz bor?"}]
    phone._cut_off = True  # the room's noise stopped the agent mid-question
    await phone._resume()
    assert phone.transcript[-1]["text"] == "Uzr, aytayotgan edim: Nechta trakingiz bor?"
    assert not phone._cut_off and phone.clocks[1].extra["resumed"]
    for task in phone._fetchers:
        await task


class OverTalkStream(FakeStream):
    """A short answer said over the agent, too short to stop it."""

    text = "Soat to'rtda"

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final(self.text, 0.1, 0.4))


async def test_words_said_over_the_agent_stop_it_and_are_answered_at_once(phone):
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=OverTalkStream) as call:
        await call.start()
        await call.until("mark")  # greeting still playing, its mark never echoed
        await call.audio(silence_ulaw(0.5))  # "soat to'rtda" over it
        reply = await call.until("mark")  # answered without waiting for the greeting to end
        assert reply[0]["event"] == "clear" and reply[-1]["mark"]["name"] == "turn-1"
        row = await call.stop()
    assert cut_answer(brain, "Soat to'rtda")
    assert row["barge_ins"] == 1 and row["turns"][1]["wait_ms"] < 1000


def test_agent_voice_is_made_louder():
    import numpy as np

    from voice_service.audio import louder_ulaw, pcm16_to_ulaw, ulaw_to_pcm16

    t = np.arange(8000) / 8000
    quiet_line = pcm16_to_ulaw((5000 * np.sin(2 * np.pi * 300 * t)).astype(np.int16))
    louder = louder_ulaw(quiet_line, 1.4)
    assert (
        abs(ulaw_to_pcm16(louder).astype(int)).mean()
        > abs(ulaw_to_pcm16(quiet_line).astype(int)).mean()
    )
    assert louder_ulaw(quiet_line, 1.0) == quiet_line
    loudest = bytes([0x80]) * 100  # full-scale mu-law stays in range
    assert len(louder_ulaw(loudest, 3.0)) == 100


async def one_reply_call(settings, action):
    """A call where the caller says one thing and the model answers with `action`."""
    from voice_service.brain import Action

    brain = HeardBrain([Action(action, {"summary": "x"} if action == "end_call" else {})])
    settings.phone_filler_ms = 0
    async with DirectCall(settings, brain=brain) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(1.0))
        await call.until("mark")
        await call.mark("turn-1")
        row = await call.stop()
    return call.hung_up, row


async def test_the_agent_does_not_hang_up_after_one_answer(phone):
    hung_up, row = await one_reply_call(phone, "end_call")
    assert not hung_up and row["ended"] == "caller hung up"
    assert row["turns"][1]["end_call_ignored"] is True


async def test_an_opt_out_still_ends_the_call_at_once(phone):
    hung_up, row = await one_reply_call(phone, "record_opt_out")
    assert hung_up and row["ended"] == "agent ended the call"


def test_uzbek_aqsh_is_sent_to_tts_as_one_word():
    from voice_service.speech.pronounce import for_tts

    assert for_tts("AQShdagi", "uz") == "Akshdagi"


async def test_voicemail_is_hung_up_on_without_a_word(phone):
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=VoicemailStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(0.5))
        row = await call.stop()
    assert brain.heard == []  # no reply, no goodbye left on the tape
    assert row["ended"] == "voicemail"


def test_voicemail_prompts_are_recognised():
    from voice_service.speech.guard import voicemail

    assert voicemail("Please leave a message after the beep")
    assert voicemail("Абонент недоступен, оставьте сообщение после сигнала")
    assert voicemail("Iltimos, signaldan keyin xabar qoldiring")
    assert not voicemail("Hozir bandman, keyinroq qo'ng'iroq qiling")
    assert not voicemail("I'm not available on Friday, call me Monday")
    # an English prompt through the Uzbek STT, from a real call
    assert voicemail("to'rt is not available.")
    assert voicemail("bir, bir, bir, bir, bir, bir, bir, bir, bir, bir.")
    assert not voicemail("Ha, ha, ha, bo'ladi")
    # a company's phone menu, from a real call
    assert voicemail(
        "This call might be monitored and recorded. If you know your parties extension"
    )
    assert voicemail("For dispatch, dial 1.") and voicemail("For billing press two")
    assert not voicemail("I have 12 trucks, call me at 2")


class LateHelloStream(FakeStream):
    """The caller half heard the greeting and only now says hello back."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(Final("Shunaqa, ha.", 0.1, 0.9))
        if before < 32000 <= self.pushed:
            self.on_final(Final("Vaalaykum assalom.", 1.0, 1.9))


async def test_a_hello_back_early_in_the_call_is_answered(phone):
    phone.phone_filler_ms = 0
    brain = HeardBrain()
    async with DirectCall(phone, brain=brain, stt=LateHelloStream) as call:
        await call.start()
        await call.until("mark")
        await call.mark("turn-0")
        await call.audio(silence_ulaw(0.5))
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-1"
        await call.mark("turn-1")
        await call.audio(silence_ulaw(0.5))
        assert (await call.until("mark"))[-1]["mark"]["name"] == "turn-2"
        await call.stop()
    assert brain.heard[-1] == "Vaalaykum assalom."  # the model greets back, not silence

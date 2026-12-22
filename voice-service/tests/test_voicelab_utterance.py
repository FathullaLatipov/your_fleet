import asyncio

import numpy as np

from voice_service.speech.voicelab_utterance import VoiceLabUtteranceSTT


class FakeSpeech:
    def __init__(self, text="Bizda o'n beshta trak bor", error=None):
        self.text, self.error, self.calls = text, error, []

    async def transcribe(self, wav, language):
        self.calls.append((len(wav), language))
        if self.error:
            raise RuntimeError(self.error)
        return self.text


def tone(ms, amp=6000):
    t = np.arange(16 * ms) / 16000
    return (amp * np.sin(2 * np.pi * 300 * t)).astype("<i2").tobytes()


def quiet(ms):
    return b"\x00\x00" * (16 * ms)


async def test_one_utterance_is_cut_on_silence_and_sent_once():
    finals, errors = [], []
    speech = FakeSpeech()
    stt = VoiceLabUtteranceSTT(
        None, "uz", finals.append, None, errors.append, silence_ms=600, speech=speech
    )
    stt.push(quiet(300) + tone(800) + quiet(700))
    for task in stt._tasks:
        await task
    assert len(speech.calls) == 1 and speech.calls[0][1] == "uz"
    assert finals[0].text.startswith("Bizda") and errors == []
    assert 0.25 <= finals[0].speech_start_s <= 0.35 and 1.05 <= finals[0].speech_end_s <= 1.15


async def test_talking_long_enough_is_reported_once_as_a_partial():
    from types import SimpleNamespace

    from voice_service.speech.voicelab_utterance import STILL_TALKING

    partials = []
    settings = SimpleNamespace(phone_barge_in_ms=600)
    stt = VoiceLabUtteranceSTT(settings, "uz", [].append, partials.append, speech=FakeSpeech())
    stt.push(tone(400) + quiet(700))  # "ha": too short to stop the agent
    assert partials == ["…"]
    stt.push(tone(1000) + quiet(700))
    assert partials == ["…", "…", STILL_TALKING]
    for task in stt._tasks:
        await task

    off = []
    stt = VoiceLabUtteranceSTT(
        SimpleNamespace(phone_barge_in_ms=0), "uz", [].append, off.append, speech=FakeSpeech()
    )
    stt.push(tone(1000) + quiet(700))
    assert off == ["…"]
    for task in stt._tasks:
        await task


async def test_quieter_speech_than_the_caller_does_not_stop_the_agent():
    from types import SimpleNamespace

    from voice_service.speech.voicelab_utterance import STILL_TALKING

    partials = []
    settings = SimpleNamespace(phone_barge_in_ms=600, phone_barge_in_level=0.5)
    stt = VoiceLabUtteranceSTT(settings, "uz", [].append, partials.append, speech=FakeSpeech())
    for _ in range(3):  # the caller's own voice, close to the phone
        stt.push(tone(300, amp=8000) + quiet(700))
    assert stt.caller_level() is not None
    partials.clear()
    stt.push(tone(1000, amp=2000) + quiet(700))  # someone beside them: a quarter as loud
    assert STILL_TALKING not in partials
    stt.push(tone(1000, amp=7000) + quiet(700))  # the caller again
    assert STILL_TALKING in partials
    for task in stt._tasks:
        await task


async def test_finals_say_how_loud_they_were_against_the_caller():
    finals = []
    stt = VoiceLabUtteranceSTT(None, "uz", finals.append, speech=FakeSpeech())
    for _ in range(3):  # the caller
        stt.push(tone(300, amp=8000) + quiet(700))
    stt.push(tone(500, amp=2000) + quiet(700))  # someone beside them
    for task in stt._tasks:
        await task
    assert [f.level for f in finals[:3]] == [None, None, None]  # not learned yet
    assert finals[3].level is not None and finals[3].level < 0.5


async def test_short_noise_and_errors_are_not_retried():
    finals, errors = [], []
    speech = FakeSpeech(error="insufficient_credits")
    stt = VoiceLabUtteranceSTT(
        None, "uz", finals.append, None, errors.append, silence_ms=600, speech=speech
    )
    stt.push(tone(100) + quiet(700))  # 100 ms click: not speech
    stt.push(tone(500) + quiet(700))
    for task in stt._tasks:
        await task
    assert len(speech.calls) == 1 and finals == [] and "insufficient_credits" in errors[0]


async def test_long_speech_is_cut_before_voicelab_limit():
    from voice_service.speech.voicelab_utterance import MAX_UTTERANCE_MS, VoiceLabUtteranceSTT

    sent = []

    class Speech:
        async def transcribe(self, wav, language):
            sent.append(len(wav))
            return "matn"

    finals = []
    stt = VoiceLabUtteranceSTT(None, "uz", finals.append, speech=Speech(), threshold=100.0)
    loud = (np.full(320, 3000, dtype="<i2")).tobytes()  # 20 ms
    for _ in range(MAX_UTTERANCE_MS // 20 + 10):
        stt.push(loud)
    await asyncio.gather(*stt._tasks)
    assert len(finals) == 1 and max(sent) <= 16000 * 2 * 31 + 44


async def test_streaming_sends_audio_while_speaking_and_keeps_order():
    events = []

    class Stream:
        def __init__(self, n):
            self.n, self.bytes = n, 0

        async def open(self):
            events.append(("open", self.n))

        async def send(self, pcm):
            self.bytes += len(pcm)

        async def finish(self):
            await asyncio.sleep(0.05 if self.n == 0 else 0)  # the first one answers last
            events.append(("final", self.n, self.bytes))
            return f"gap {self.n}"

        async def close(self):
            pass

    class Speech:
        opened = 0

        def open_stream(self, language):
            Speech.opened += 1
            return Stream(Speech.opened - 1)

    finals = []
    stt = VoiceLabUtteranceSTT(None, "uz", finals.append, speech=Speech(), silence_ms=100)
    loud, quiet = np.full(320, 3000, dtype="<i2").tobytes(), np.zeros(320, dtype="<i2").tobytes()
    for _ in range(2):
        for _ in range(15):
            stt.push(loud)
        for _ in range(6):
            stt.push(quiet)
        await asyncio.sleep(0)
    await asyncio.gather(*stt._tasks)
    assert stt.streaming and [f.text for f in finals] == ["gap 0", "gap 1"]
    assert all(e[2] > 0 for e in events if e[0] == "final")


async def test_overloaded_stream_is_retried_whole(monkeypatch):
    import voice_service.speech.voicelab_utterance as vu

    monkeypatch.setattr(vu, "RETRY_DELAYS", (0, 0))
    calls = []

    class Broken:
        async def open(self):
            pass

        async def send(self, pcm):
            raise RuntimeError("overloaded STT is busy")

        async def finish(self):
            return ""

        async def close(self):
            pass

    class Speech:
        def open_stream(self, language):
            return Broken()

        async def transcribe(self, wav, language):
            calls.append(len(wav))
            if len(calls) == 1:
                raise RuntimeError("overloaded STT is busy")
            return "Xizmat narxi qancha?"

    finals, errors = [], []
    stt = VoiceLabUtteranceSTT(
        None, "uz", finals.append, None, errors.append, speech=Speech(), silence_ms=100
    )
    loud, quiet = np.full(320, 3000, dtype="<i2").tobytes(), np.zeros(320, dtype="<i2").tobytes()
    for _ in range(30):
        stt.push(loud)
    for _ in range(6):
        stt.push(quiet)
    await asyncio.gather(*stt._tasks)
    assert [f.text for f in finals] == ["Xizmat narxi qancha?"] and not errors
    assert len(calls) == 2 and calls[0] > 16000  # the whole utterance went again

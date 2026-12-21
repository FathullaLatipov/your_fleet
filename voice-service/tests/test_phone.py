"""Phone test path, simulated end to end without Twilio or any paid API."""

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import voice_service.phone_live as phone_live
from voice_service.phone_app import create_phone_app, same_number
from voice_service.phone_live import PhoneCall, silence_ulaw
from voice_service.speech.azure_stream import Final
from voice_service.telephony.twilio import compute_signature

ULAW_REPLY = b"\x7f" * 4000  # 0.5 s of mu-law per TTS chunk


class FakeStream:
    """A final after 1 s of caller audio (16 kHz PCM16 after resampling), a partial at 0.5 s."""

    instances: list = []

    def __init__(self, settings, language, on_final, on_partial, on_error, phrases, silence_ms):
        self.on_final, self.on_partial, self.on_error = on_final, on_partial, on_error
        self.language = language
        self.pushed = 0
        self.stopped = False
        FakeStream.instances.append(self)

    async def start(self):
        pass

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_partial("Bizda o'n beshta")
        if before < 32000 <= self.pushed:
            self.on_final(Final("Bizda AQSh bo'yicha o'n beshta trak bor", 0.1, 0.9))

    async def stop(self):
        self.stopped = True


class FakeTTS:
    texts: list = []

    def __init__(self, settings):
        self.voice_id = settings.elevenlabs_voice_id

    async def stream(self, text, language):
        FakeTTS.texts.append(text)
        yield ULAW_REPLY
        yield ULAW_REPLY

    async def aclose(self):
        pass


@pytest.fixture
def phone(settings, tmp_path, monkeypatch):
    monkeypatch.setattr(phone_live, "CALL_LOG", tmp_path / "calls.jsonl")
    settings.twilio_auth_token = "tok"
    settings.twilio_test_to = "+998 90 123 45 67"
    settings.public_base_url = "https://example.ngrok.app"
    FakeStream.instances, FakeTTS.texts = [], []

    def factory(call_settings, send, hang_up, **kw):
        return PhoneCall(
            call_settings, send, hang_up, stt_factory=FakeStream, tts_factory=FakeTTS, **kw
        )

    app = create_phone_app(settings, call_factory=factory)
    return TestClient(app), settings, tmp_path / "calls.jsonl"


def start_event(lang="uz", voice=""):
    return {
        "event": "start",
        "start": {
            "streamSid": "MZ1",
            "callSid": "CA1",
            "customParameters": {"lang": lang, "voice": voice},
        },
    }


def media(ulaw: bytes) -> dict:
    return {
        "event": "media",
        "media": {"track": "inbound", "payload": base64.b64encode(ulaw).decode()},
    }


def until(ws, kind, audio=None):
    seen = []
    while True:
        ev = json.loads(ws.receive_text())
        seen.append(ev)
        if ev["event"] == "media" and audio is not None:
            audio.append(base64.b64decode(ev["media"]["payload"]))
        if ev["event"] == kind:
            return seen


def test_simulated_call_greets_answers_marks_and_logs(phone):
    client, _, log = phone
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event(voice="Rina")))
        audio = []
        greet = until(ws, "mark", audio)
        assert greet[-1]["mark"]["name"] == "turn-0" and len(b"".join(audio)) == 8000
        assert all(e["streamSid"] == "MZ1" for e in greet)
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))

        ws.send_text(json.dumps(media(silence_ulaw(1.0))))  # 1 s of caller audio -> a final
        reply = until(ws, "mark")
        assert reply[-1]["mark"]["name"] == "turn-1"
        assert not any(e["event"] == "clear" for e in reply)  # agent was quiet: no barge-in
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-1"}}))
        ws.send_text(json.dumps({"event": "stop"}))
    row = json.loads(log.read_text().splitlines()[-1])
    assert row["call_sid"] == "CA1" and row["ended"] == "caller hung up"
    assert row["turns"][1]["play_start_ms"] is not None and row["tts_chars"] > 0
    assert FakeStream.instances[0].stopped


def test_caller_talking_over_the_agent_clears_its_audio(phone):
    client, _, log = phone
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")  # greeting sent, not yet heard (no mark echoed)
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # partial while the agent speaks
        assert until(ws, "clear")[-1]["streamSid"] == "MZ1"
        ws.send_text(json.dumps({"event": "stop"}))
    assert json.loads(log.read_text())["barge_ins"] == 1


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


def test_call_follows_the_caller_into_english(phone):
    client, settings, log = phone
    settings.elevenlabs_voices = {"Rina": "uz-voice", "Chrissy": "en-voice"}
    settings.elevenlabs_default_voice = {"uz": "Rina", "en": "Chrissy"}

    def factory(call_settings, send, hang_up, **kw):
        return PhoneCall(
            call_settings,
            send,
            hang_up,
            stt_factory=FakeStream,
            tts_factory=FakeTTS,
            brain=EnglishBrain(),
            **kw,
        )

    client = TestClient(create_phone_app(settings, call_factory=factory))
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "stop"}))
    row = json.loads(log.read_text().splitlines()[-1])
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


def test_slow_reply_is_preceded_by_a_short_filler(phone):
    client, settings, log = phone
    settings.phone_filler_ms = 100  # SlowBrain answers after 0.4 s

    def factory(call_settings, send, hang_up, **kw):
        return PhoneCall(
            call_settings,
            send,
            hang_up,
            stt_factory=FakeStream,
            tts_factory=FakeTTS,
            brain=SlowBrain(),
            **kw,
        )

    client = TestClient(create_phone_app(settings, call_factory=factory))
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "stop"}))
    row = json.loads(log.read_text().splitlines()[-1])
    assert row["fillers"] == 1 and row["turns"][1]["filler"] == "Bir soniya."
    assert row["language_switches"] == []


class BrokeBrain(EnglishBrain):
    async def reply(self, text, on_sentence, on_first_text):
        raise RuntimeError("Your credit balance is too low")


def test_model_failure_ends_the_call_politely(phone):
    client, settings, log = phone

    def factory(call_settings, send, hang_up, **kw):
        return PhoneCall(
            call_settings,
            send,
            hang_up,
            stt_factory=FakeStream,
            tts_factory=FakeTTS,
            brain=BrokeBrain(),
            **kw,
        )

    client = TestClient(create_phone_app(settings, call_factory=factory))
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-1"}}))
        ws.send_text(json.dumps({"event": "stop"}))
    row = json.loads(log.read_text().splitlines()[-1])
    assert "credit balance" in row["error"]
    assert any("texnik nosozlik" in t for t in FakeTTS.texts)
    assert row["ended"] == "agent ended the call"


class LostStream(FakeStream):
    """VoiceLab gave up on the caller's words."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 32000 <= self.pushed:
            self.on_error("VoiceLab STT: overloaded STT is busy")


def test_lost_words_make_the_agent_ask_again(phone):
    client, settings, log = phone

    def factory(call_settings, send, hang_up, **kw):
        return PhoneCall(
            call_settings, send, hang_up, stt_factory=LostStream, tts_factory=FakeTTS, **kw
        )

    client = TestClient(create_phone_app(settings, call_factory=factory))
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))
        assert until(ws, "mark")[-1]["mark"]["name"] == "turn-1"
        ws.send_text(json.dumps({"event": "stop"}))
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


def phone_with(settings, brain, stt=FakeStream):
    def factory(call_settings, send, hang_up, **kw):
        return PhoneCall(
            call_settings, send, hang_up, stt_factory=stt, tts_factory=FakeTTS, brain=brain, **kw
        )

    return TestClient(create_phone_app(settings, call_factory=factory))


def test_a_caller_who_pauses_mid_sentence_is_answered_once(phone):
    _, settings, log = phone
    settings.phone_filler_ms = 0
    brain = HeardBrain()
    client = phone_with(settings, brain, PausingStream)
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # "...iboratki," then a pause
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # "narxi qancha?"
        assert until(ws, "mark")[-1]["mark"]["name"] == "turn-1"
        ws.send_text(json.dumps({"event": "stop"}))
    assert brain.heard == ["Ha, savolim shundan iboratki, narxi qancha?"]


def test_wanting_a_manager_does_not_hang_up(phone):
    from voice_service.brain import Action

    _, settings, log = phone
    hung_up = []
    brain = HeardBrain([Action("transfer_to_human", {"reason": "menejer"})])

    def factory(call_settings, send, hang_up, **kw):
        async def record_hang_up():
            hung_up.append(True)

        return PhoneCall(
            call_settings,
            send,
            record_hang_up,
            stt_factory=FakeStream,
            tts_factory=FakeTTS,
            brain=brain,
            **kw,
        )

    client = TestClient(create_phone_app(settings, call_factory=factory))
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-1"}}))
        ws.send_text(json.dumps({"event": "stop"}))
    row = json.loads(log.read_text().splitlines()[-1])
    assert not hung_up and row["ended"] == "caller hung up"


class InterruptingStream(FakeStream):
    """VoiceLab-like: no text partials, only "still talking", then the caller's words."""

    def push(self, pcm):
        from voice_service.speech.voicelab_utterance import STILL_TALKING

        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_partial(STILL_TALKING)
        if before < 32000 <= self.pushed:
            self.on_final(Final("To'xtang, narxi qancha?", 0.1, 0.9))


def test_caller_talking_over_the_agent_stops_it_and_is_answered(phone):
    _, settings, log = phone
    settings.phone_filler_ms = 0
    brain = HeardBrain()
    client = phone_with(settings, brain, InterruptingStream)
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")  # greeting sent, still playing (no mark echoed)
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # talking over it
        assert until(ws, "clear")[-1]["event"] == "clear"
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # their words arrive
        assert until(ws, "mark")[-1]["mark"]["name"] == "turn-1"
        ws.send_text(json.dumps({"event": "stop"}))
    assert cut_answer(brain, "To'xtang, narxi qancha?")
    row = json.loads(log.read_text().splitlines()[-1])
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


def test_someone_beside_the_caller_neither_stops_nor_steers_the_agent(phone):
    _, settings, log = phone
    settings.phone_filler_ms = 0
    brain = HeardBrain()
    client = phone_with(settings, brain, BesideStream)
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")  # greeting playing
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # the room talks
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps({"event": "stop"}))
    assert brain.heard == []  # not answered
    row = json.loads(log.read_text().splitlines()[-1])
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


def test_words_said_over_the_agent_stop_it_and_are_answered_at_once(phone):
    _, settings, log = phone
    settings.phone_filler_ms = 0
    brain = HeardBrain()
    client = phone_with(settings, brain, OverTalkStream)
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")  # greeting still playing, its mark never echoed
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # "soat to'rtda" over it
        reply = until(ws, "mark")  # answered without waiting for the greeting to end
        assert reply[0]["event"] == "clear" and reply[-1]["mark"]["name"] == "turn-1"
        ws.send_text(json.dumps({"event": "stop"}))
    assert cut_answer(brain, "Soat to'rtda")
    row = json.loads(log.read_text().splitlines()[-1])
    assert row["barge_ins"] == 1 and row["turns"][1]["wait_ms"] < 1000


def test_agent_voice_is_made_louder(phone):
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


def one_reply_call(settings, log, action):
    """A call where the caller says one thing and the model answers with `action`."""
    from voice_service.brain import Action

    hung_up = []
    brain = HeardBrain([Action(action, {"summary": "x"} if action == "end_call" else {})])

    def factory(call_settings, send, hang_up, **kw):
        async def record_hang_up():
            hung_up.append(True)

        return PhoneCall(
            call_settings,
            send,
            record_hang_up,
            stt_factory=FakeStream,
            tts_factory=FakeTTS,
            brain=brain,
            **kw,
        )

    settings.phone_filler_ms = 0
    client = TestClient(create_phone_app(settings, call_factory=factory))
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-1"}}))
        ws.send_text(json.dumps({"event": "stop"}))
    return hung_up, json.loads(log.read_text().splitlines()[-1])


def test_the_agent_does_not_hang_up_after_one_answer(phone):
    _, settings, log = phone
    hung_up, row = one_reply_call(settings, log, "end_call")
    assert not hung_up and row["ended"] == "caller hung up"
    assert row["turns"][1]["end_call_ignored"] is True


def test_an_opt_out_still_ends_the_call_at_once(phone):
    _, settings, log = phone
    hung_up, row = one_reply_call(settings, log, "record_opt_out")
    assert hung_up and row["ended"] == "agent ended the call"


def test_uzbek_aqsh_is_sent_to_tts_as_one_word(settings):
    from voice_service.speech.pronounce import for_tts

    assert for_tts("AQShdagi", "uz") == "Akshdagi"


def sign(settings, path, params):
    url = settings.public_base_url + path
    return compute_signature(settings.twilio_auth_token, url, params)


def test_voice_webhook_streams_only_the_test_number(phone):
    client, settings, _ = phone
    path = "/twilio/phone-voice?lang=en&voice=Chrissy"
    ok = {"To": "+998901234567", "CallSid": "CA1"}
    r = client.post(path, data=ok, headers={"X-Twilio-Signature": sign(settings, path, ok)})
    assert r.status_code == 200 and "wss://example.ngrok.app/twilio/phone-stream" in r.text
    assert 'name="voice" value="Chrissy"' in r.text

    other = {"To": "+15550001111", "CallSid": "CA2"}
    r = client.post(path, data=other, headers={"X-Twilio-Signature": sign(settings, path, other)})
    assert "<Hangup/>" in r.text

    r = client.post(path, data=ok, headers={"X-Twilio-Signature": "forged"})
    assert r.status_code == 403


def test_same_number_ignores_formatting():
    assert same_number("+998 (90) 123-45-67", "998901234567")
    assert not same_number("", "")
    assert not same_number("+998901234567", "+998901234568")


async def test_test_call_has_time_limit_and_no_recording(settings):
    import httpx

    from voice_service.telephony.twilio import TwilioClient

    sent = []

    def handler(req):
        sent.append(dict(httpx.QueryParams(req.content.decode())))
        return httpx.Response(201, json={"sid": "CA123"})

    settings.twilio_from_number = "+15550000000"
    client = TwilioClient(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://x")
    )
    assert (
        await client.create_test_call("+998901234567", "https://h/twilio/phone-voice", 180)
        == "CA123"
    )
    assert sent[0]["TimeLimit"] == "180" and "Record" not in sent[0]
    assert sent[0]["To"] == "+998901234567"


class VoicemailStream(FakeStream):
    """The carrier's answering machine picks up."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 16000 <= self.pushed:
            self.on_final(
                Final(
                    "The call has been forwarded to voicemail. At the tone, please record "
                    "your message.",
                    0.1,
                    3.0,
                )
            )


def test_voicemail_is_hung_up_on_without_a_word(phone):
    _, settings, log = phone
    settings.phone_filler_ms = 0
    brain = HeardBrain()
    client = phone_with(settings, brain, VoicemailStream)
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))
        ws.send_text(json.dumps({"event": "stop"}))
    assert brain.heard == []  # no reply, no goodbye left on the tape
    assert json.loads(log.read_text().splitlines()[-1])["ended"] == "voicemail"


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


def test_a_hello_back_early_in_the_call_is_answered(phone):
    _, settings, log = phone
    settings.phone_filler_ms = 0
    brain = HeardBrain()
    client = phone_with(settings, brain, LateHelloStream)
    with client.websocket_connect("/twilio/phone-stream") as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))
        assert until(ws, "mark")[-1]["mark"]["name"] == "turn-1"
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-1"}}))
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))
        assert until(ws, "mark")[-1]["mark"]["name"] == "turn-2"
        ws.send_text(json.dumps({"event": "stop"}))
    assert brain.heard[-1] == "Vaalaykum assalom."  # the model greets back, not silence

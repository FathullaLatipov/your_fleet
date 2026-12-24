"""Shared test harness: fake STT/TTS streams, mu-law media helpers, and a direct
`PhoneCall` driver. No Twilio, no network, no paid API."""

import asyncio
import base64
import json

from voice_service.config import Settings
from voice_service.phone_live import PhoneCall
from voice_service.speech.azure_stream import Final

ULAW_REPLY = b"\x7f" * 4000  # 0.5 s of mu-law per TTS chunk


class FakeStream:
    """A final after 1 s of caller audio (16 kHz PCM16 after resampling), a partial at 0.5 s."""

    instances: list = []

    def __init__(self, settings, language, on_final, on_partial, on_error, phrases, silence_ms):
        self.on_final, self.on_partial, self.on_error = on_final, on_partial, on_error
        self.language = language
        self.silence_ms = silence_ms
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


def media(ulaw: bytes) -> dict:
    return {
        "event": "media",
        "media": {"track": "inbound", "payload": base64.b64encode(ulaw).decode()},
    }


def until(ws, kind, audio=None):
    """Blocking read from a (Starlette TestClient) websocket until an event of `kind`."""
    seen = []
    while True:
        ev = json.loads(ws.receive_text())
        seen.append(ev)
        if ev["event"] == "media" and audio is not None:
            audio.append(base64.b64decode(ev["media"]["payload"]))
        if ev["event"] == kind:
            return seen


def call_settings(settings: Settings, lang: str, voice: str) -> Settings:
    """Per-call settings for a language and named voice (what the session layer does)."""
    lang = lang if lang in ("uz", "en") else "uz"
    call = settings.for_language(lang)
    voice = voice or call.elevenlabs_default_voice.get(lang, "")
    if voice in call.elevenlabs_voices:
        call = call.model_copy(update={"elevenlabs_voice_id": call.elevenlabs_voices[voice]})
    return call


class DirectCall:
    """Drives a `PhoneCall` directly: events in via `handle`, events out via a queue.

    Replaces the old Twilio websocket app. Outbound events (media/mark/clear) are read with
    `until`; `stop()` ends the stream and closes the call, leaving the report on `.report`.
    """

    def __init__(
        self,
        settings: Settings,
        brain=None,
        stt=FakeStream,
        tts=FakeTTS,
        lang: str = "uz",
        voice: str = "",
        **kw,
    ):
        self.out: asyncio.Queue = asyncio.Queue()
        self.hung_up: list[bool] = []
        self.report: dict | None = None
        self._lang, self._voice = lang, voice
        self.settings = settings
        self.phone = PhoneCall(
            call_settings(settings, lang, voice),
            self.out.put,
            self._record_hang_up,
            stt_factory=stt,
            tts_factory=tts,
            brain=brain,
            settings_for=lambda language: call_settings(settings, language, ""),
            **kw,
        )

    async def _record_hang_up(self) -> None:
        self.hung_up.append(True)

    async def __aenter__(self) -> "DirectCall":
        return self

    async def __aexit__(self, *exc) -> None:
        if self.report is None:
            self.report = await self.phone.close()

    async def start(self, voice: str = "") -> None:
        await self.send(
            {
                "event": "start",
                "start": {
                    "streamSid": "MZ1",
                    "callSid": "CA1",
                    "customParameters": {"lang": self._lang, "voice": voice or self._voice},
                },
            }
        )

    async def send(self, msg: dict) -> None:
        await self.phone.handle(msg)
        await asyncio.sleep(0.02)  # the transport hop: let the call's tasks make progress

    async def mark(self, name: str) -> None:
        await self.send({"event": "mark", "mark": {"name": name}})

    async def audio(self, ulaw: bytes) -> None:
        await self.send(media(ulaw))

    async def until(self, kind: str, audio: list | None = None, timeout: float = 5.0) -> list:
        seen: list = []

        async def read() -> list:
            while True:
                ev = await self.out.get()
                seen.append(ev)
                if ev["event"] == "media" and audio is not None:
                    audio.append(base64.b64decode(ev["media"]["payload"]))
                if ev["event"] == kind:
                    return seen

        return await asyncio.wait_for(read(), timeout)

    async def stop(self) -> dict:
        await self.send({"event": "stop"})
        self.report = await self.phone.close()
        return self.report

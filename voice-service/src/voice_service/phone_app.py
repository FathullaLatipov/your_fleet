"""Web service for the phone test (`call-agent phone-serve`).

POST /twilio/phone-voice   Twilio asks what to do with the answered call -> TwiML
                           that streams the audio to /twilio/phone-stream. Only for a
                           signed request whose To is TWILIO_TEST_TO; otherwise hang up.
WS   /twilio/phone-stream  the Media Stream, handled by `PhoneCall`.
GET  /health

Language and voice ride on the webhook URL (?lang=uz&voice=Rina), which the Twilio
signature covers, and on to the stream as <Parameter>s.
"""

import json
import logging

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from voice_service.config import Settings
from voice_service.phone_live import PhoneCall
from voice_service.telephony.twilio import (
    TwilioClient,
    request_signature,
    signature_is_valid,
    stream_twiml,
)

log = logging.getLogger(__name__)
HANGUP = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'
LANGUAGES = ("uz", "en")


def same_number(a: str | None, b: str | None) -> bool:
    digits = lambda n: "".join(ch for ch in (n or "") if ch.isdigit())  # noqa: E731
    return bool(digits(a)) and digits(a) == digits(b)


def call_settings(settings: Settings, lang: str, voice: str) -> Settings:
    lang = lang if lang in LANGUAGES else "uz"
    call = settings.for_language(lang)
    voice = voice or call.elevenlabs_default_voice.get(lang, "")
    if voice in call.elevenlabs_voices:
        call = call.model_copy(update={"elevenlabs_voice_id": call.elevenlabs_voices[voice]})
    return call


def create_phone_app(
    settings: Settings, twilio: TwilioClient | None = None, call_factory=PhoneCall
) -> FastAPI:
    app = FastAPI(title="call-agent phone test")
    twilio = twilio or (TwilioClient(settings) if settings.twilio_enabled else None)
    reports: list[dict] = []

    @app.get("/health")
    async def health() -> dict:
        return {
            "twilio": "on" if twilio else "off",
            "test_to_set": bool(settings.twilio_test_to),
            "public_base_url_set": bool(settings.public_base_url),
            "tts": "elevenlabs",
            "kommo": "off",
            "calls_finished": len(reports),
        }

    @app.post("/twilio/phone-voice")
    async def voice(request: Request, lang: str = "uz", voice: str = "") -> Response:
        params = {k: str(v) for k, v in (await request.form()).items()}
        if not settings.webhook_signing_key:
            raise HTTPException(503, "TWILIO_AUTH_TOKEN is not set")
        url = f"{settings.public_base_url}{request.url.path}"
        if request.url.query:
            url += f"?{request.url.query}"
        sig = request_signature(request.headers)
        if not signature_is_valid(settings.webhook_signing_key, url, params, sig):
            raise HTTPException(403, "invalid Twilio signature")
        if not any(same_number(params.get("To"), n) for n in settings.test_numbers):
            return Response(HANGUP, media_type="application/xml")
        ws_url = settings.public_base_url.replace("https://", "wss://", 1) + "/twilio/phone-stream"
        return Response(
            stream_twiml(ws_url, {"lang": lang, "voice": voice}), media_type="application/xml"
        )

    @app.websocket("/twilio/phone-stream")
    async def stream(ws: WebSocket) -> None:
        await ws.accept()
        call: PhoneCall | None = None

        async def send(event: dict) -> None:
            await ws.send_text(json.dumps(event))

        try:
            while True:
                msg = json.loads(await ws.receive_text())
                if msg.get("event") == "start" and call is None:
                    custom = msg["start"].get("customParameters", {})
                    call_sid = msg["start"].get("callSid", "")

                    async def hang_up(sid=call_sid) -> None:
                        if twilio and sid:
                            await twilio.hang_up(sid)

                    call = call_factory(
                        call_settings(settings, custom.get("lang", "uz"), custom.get("voice", "")),
                        send,
                        hang_up,
                        settings_for=lambda lang: call_settings(settings, lang, ""),
                    )
                if call is None:
                    continue
                if not await call.handle(msg):
                    break
        except WebSocketDisconnect:
            pass
        finally:
            if call is not None:
                report = await call.close()
                reports.append(report)
                log.warning("phone call finished: %s", json.dumps(report))

    return app

"""FastAPI intake + the WS call session.

POST /calls     the backend dispatches a call job here (Task 5a).
WS   /stream?call_id=N   the Node RingCentral edge streams the answered call's audio here
                         as Twilio-shaped frames; PhoneCall runs the STT->Claude->TTS loop,
                         and when it ends the result is POSTed to the job's callback_url
                         (and the recording PUT, once Task 6 wires a Recorder).

The service is stateless: a single SIP device means one live call at a time, so the dial
worker (jobs.py) waits for each session to finalize before dialing the next.
"""

import asyncio
import hmac
import json
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from voice_service import callback
from voice_service.config import Settings
from voice_service.jobs import Job, JobStore, worker
from voice_service.phone_live import PhoneCall
from voice_service.profiles.shop_quote import build_shop_brain, opening_line
from voice_service.result import build_result

log = logging.getLogger(__name__)
LANGUAGES = ("uz", "en", "ru")


class CallIn(BaseModel):
    call_id: str
    phone_e164: str
    context: dict
    callback_url: str
    record: bool = False
    lang: str = "en"


def call_settings(settings: Settings, lang: str = "en") -> Settings:
    """Settings for one shop call: the call language with its default ElevenLabs voice."""
    call = settings.for_language(lang if lang in LANGUAGES else "en")
    voice = call.elevenlabs_default_voice.get(call.language, "")
    if voice in call.elevenlabs_voices:
        call = call.model_copy(update={"elevenlabs_voice_id": call.elevenlabs_voices[voice]})
    return call


def create_app(
    settings: Settings | None = None,
    start_worker: bool = True,
    call_factory=PhoneCall,
) -> FastAPI:
    settings = settings or Settings()
    store = JobStore()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(worker(store, settings)) if start_worker else None
        yield
        if task:
            task.cancel()

    app = FastAPI(lifespan=lifespan)
    app.state.store = store
    app.state.settings = settings

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        expected = f"Bearer {settings.voice_service_token}"
        if not settings.voice_service_token or not hmac.compare_digest(
            (authorization or "").encode(), expected.encode()
        ):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/calls", status_code=202, dependencies=[Depends(require_auth)])
    async def create_call(body: CallIn) -> dict:
        store.add(
            Job(
                call_id=body.call_id,
                phone=body.phone_e164,
                context=body.context,
                callback_url=body.callback_url,
                record=body.record,
                lang=body.lang,
            )
        )
        return {"call_id": body.call_id}

    @app.websocket("/stream")
    async def stream(ws: WebSocket) -> None:
        await ws.accept()
        call_id = ws.query_params.get("call_id", "")
        job: Job | None = None
        phone: PhoneCall | None = None
        finalized = False

        async def send(event: dict) -> None:
            await ws.send_text(json.dumps(event))

        try:
            while True:
                msg = json.loads(await ws.receive_text())
                if msg.get("event") == "start" and phone is None:
                    job = store.jobs.get(call_id)
                    if job is None:  # authorization: only a known in-flight call may stream
                        await ws.close(code=1008)
                        return
                    phone = call_factory(
                        call_settings(settings, job.lang),
                        send,
                        hang_up=None,
                        brain=build_shop_brain(settings, job.context),
                        recording_notice=True,
                        greeting=opening_line(job.context["carrier_name"]),
                    )
                if phone is None:
                    continue
                if not await phone.handle(msg):
                    break
        except WebSocketDisconnect:
            pass
        finally:
            if phone is not None and not finalized:
                finalized = True  # exactly one terminal result per call
                await _finalize(settings, job, phone)
            store.finish(call_id)  # release the worker to dial the next job

    return app


async def _finalize(settings: Settings, job: Job, phone: PhoneCall) -> None:
    report = await phone.close()
    voicemail = getattr(phone, "voicemail", False)
    answered = not voicemail and any(t.get("who") == "caller" for t in phone.transcript)
    body = build_result(
        phone.actions, phone.transcript, report, answered=answered, voicemail=voicemail
    )
    token = settings.voice_service_token
    try:
        await callback.post_result(job.callback_url, token, body)
    except Exception:
        log.error("result callback failed call_id=%s", job.call_id)
        return
    # Task 6 wires a Recorder onto the session; until then there is no file to upload.
    recording_path = getattr(phone, "recording_path", None)
    if recording_path and body["outcome"] != "declined":
        try:
            await callback.put_recording(job.callback_url, token, recording_path)
        except Exception:
            log.error("recording upload failed call_id=%s", job.call_id)

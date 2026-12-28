"""FastAPI intake + the WS call session.

POST /calls     the backend dispatches a call job here (Task 5a).
WS   /stream?call_id=N   the Node RingCentral edge streams the answered call's audio here
                         as Twilio-shaped frames; PhoneCall runs the STT->Claude->TTS loop,
                         and when it ends the result is POSTed to the job's callback_url
                         (and the recording PUT when the call was recorded and not declined).

The service is stateless: a single SIP device means one live call at a time, so the dial
worker (jobs.py) waits for each session to finalize before dialing the next.
"""

import asyncio
import base64
import hmac
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from voice_service import callback
from voice_service.config import Settings
from voice_service.jobs import Job, JobStore, worker
from voice_service.phone_live import PhoneCall
from voice_service.profiles.shop_quote import build_shop_brain, opening_line
from voice_service.recording import Recorder
from voice_service.result import build_result

log = logging.getLogger(__name__)
LANGUAGES = ("uz", "en", "ru")


class SipInfo(BaseModel):
    """The carrier's own RingCentral SIP line (from Profile -> Integrations). Secret: the
    password is a SecretStr and inputs are hidden from validation error text. Shape checks
    beyond length are the edge's job (it answers 400 and the call fails safe)."""

    model_config = ConfigDict(hide_input_in_errors=True)

    domain: str = Field(min_length=1, max_length=253)
    outbound_proxy: str = Field(min_length=1, max_length=259)  # host:port
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=256)
    authorization_id: str = Field(min_length=1, max_length=64)

    def as_job_sip(self) -> dict:
        return {
            "domain": self.domain,
            "outbound_proxy": self.outbound_proxy,
            "username": self.username,
            "password": self.password.get_secret_value(),
            "authorization_id": self.authorization_id,
        }


class CallIn(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    call_id: str
    phone_e164: str
    context: dict
    callback_url: str
    record: bool = False
    lang: str = "en"
    # None -> the edge dials from its default line (or refuses if it has none).
    sip: SipInfo | None = Field(default=None, repr=False)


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

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default 422 echoes each offending `input` back, which for `sip` would
        # include the SIP password. Report where and why only.
        detail = [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
            for e in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": detail})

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
                sip=body.sip.as_job_sip() if body.sip is not None else None,
            )
        )
        return {"call_id": body.call_id}

    @app.websocket("/stream")
    async def stream(ws: WebSocket) -> None:
        await ws.accept()
        if not _authorized(ws, settings):  # the edge presents VOICE_SERVICE_TOKEN
            await ws.close(code=1008)
            return
        call_id = ws.query_params.get("call_id", "")
        job: Job | None = None
        phone: PhoneCall | None = None

        recorder: Recorder | None = None
        hung_up = False

        async def send(event: dict) -> None:
            if hung_up:
                return  # the call is over; the closed stream takes no more frames
            if recorder is not None and event.get("event") == "media":
                try:
                    recorder.feed_outbound(base64.b64decode(event["media"]["payload"]))
                except Exception:  # a bad payload must never break the call
                    log.warning("recording tap failed call_id=%s", call_id)
            await ws.send_text(json.dumps(event))

        async def hang_up() -> None:
            """The agent ends the call (voicemail, goodbye, time limit). The edge drops the
            SIP call when this stream closes (edge/src/bridge.ts). Without it the line
            stayed up until the edge's 10-minute timer (voicemails on 2026-12-26)."""
            nonlocal hung_up
            if hung_up:
                return
            hung_up = True
            try:
                await ws.close(code=1000)
            except Exception:  # already closed by the edge
                pass

        claimed = False
        try:
            while not hung_up:
                try:
                    raw = await ws.receive_text()
                except (WebSocketDisconnect, RuntimeError):
                    if hung_up:  # our own close, not a dropped edge
                        break
                    raise
                msg = json.loads(raw)
                if msg.get("event") == "start" and not claimed:
                    # Authorize the stream: a known in-flight job, claimed atomically so a
                    # second concurrent /stream for the same call cannot run a session too.
                    if not store.claim(call_id):
                        await ws.close(code=1008)
                        return
                    claimed = True
                    job = store.jobs[call_id]
                    recorder = Recorder(call_id, job.record, settings.recordings_dir)
                    phone = call_factory(
                        call_settings(settings, job.lang),
                        send,
                        hang_up=hang_up,
                        brain=build_shop_brain(settings, job.context),
                        recording_notice=True,
                        greeting=opening_line(job.context.get("carrier_name")),
                    )
                if phone is None:
                    continue
                if (
                    recorder is not None
                    and msg.get("event") == "media"
                    and msg["media"].get("track", "inbound") == "inbound"
                ):
                    recorder.feed_inbound(base64.b64decode(msg["media"]["payload"]))
                if not await phone.handle(msg):
                    break
        except WebSocketDisconnect:
            pass
        except Exception:
            if not claimed:
                raise
            # Claimed but the session failed to build/run: fall through to the finally,
            # which still posts exactly one terminal result and releases the worker.
            log.exception("session failed call_id=%s", call_id)
            try:
                await ws.close(code=1011)  # tell the edge to drop the call
            except Exception:
                pass
        finally:
            # Only the claiming session finalizes and releases the worker; mark_finalized
            # gates the result POST to exactly once.
            if claimed:
                try:
                    if store.mark_finalized(call_id):
                        if phone is not None:
                            await _finalize(settings, job, phone, recorder)
                        else:  # construction failed: no session to close, report `failed`
                            await _post_failed(settings, job, recorder)
                except Exception:
                    log.exception("finalize failed call_id=%s", call_id)
                finally:
                    store.finish(call_id)  # always release the sequential worker

    return app


def _authorized(ws: WebSocket, settings: Settings) -> bool:
    """The shared VOICE_SERVICE_TOKEN, from the `Authorization: Bearer <token>` header only.
    No `?token=` query fallback: the query string leaks into access logs."""
    expected = settings.voice_service_token
    if not expected:
        return False
    auth = ws.headers.get("authorization", "")
    presented = auth[7:] if auth[:7].lower() == "bearer " else ""
    return hmac.compare_digest(presented.encode(), expected.encode())


async def _post_failed(settings: Settings, job: Job, recorder: Recorder | None) -> None:
    """Terminal `failed` result for a call whose session could not be built."""
    if recorder is not None:
        try:
            recorder.finalize(False)  # never keep audio for a failed call
        except Exception:
            log.error("recording finalize failed call_id=%s", job.call_id)
    body = {
        "outcome": "failed",
        "transcript": [],
        "costs": {"llm_usd": 0.0, "tts_chars": 0, "stt_usd": 0.0},
    }
    try:
        await callback.post_result(job.callback_url, settings.voice_service_token, body)
    except Exception:
        log.error("result callback failed call_id=%s", job.call_id)


async def _finalize(
    settings: Settings, job: Job, phone: PhoneCall, recorder: Recorder
) -> None:
    report = await phone.close()
    voicemail = getattr(phone, "voicemail", False)
    answered = not voicemail and any(t.get("who") == "caller" for t in phone.transcript)
    body = build_result(
        phone.actions, phone.transcript, report, answered=answered, voicemail=voicemail
    )
    token = settings.voice_service_token
    # Fail-closed consent: keep the audio only for outcomes we retain, only if the shop
    # never declined at any point, and only if nothing it said was left unanswered when
    # the call ended; otherwise finalize() deletes it and returns None.
    unheard = bool(getattr(phone, "unheard", False))
    if unheard:
        log.info("call ended with caller words unanswered; recording not kept call_id=%s",
                 job.call_id)  # fmt: skip
    recording_path = None
    try:
        recording_path = recorder.finalize(
            _should_keep_recording(body["outcome"], phone.actions, unheard=unheard)
        )
    except Exception:
        log.error("recording finalize failed call_id=%s", job.call_id)
    try:
        try:
            await callback.post_result(job.callback_url, token, body)
        except Exception:
            log.error("result callback failed call_id=%s", job.call_id)
            return
        if recording_path:
            try:
                await callback.put_recording(job.callback_url, token, recording_path)
            except Exception:
                log.error("recording upload failed call_id=%s", job.call_id)
    finally:
        # The backend is the system of record: never leave PII audio on this host.
        if recording_path:
            try:
                Path(recording_path).unlink(missing_ok=True)
            except OSError:
                log.error("recording cleanup failed call_id=%s", job.call_id)


_KEEP_OUTCOMES = {"quoted", "no_quote", "callback_requested"}


def _should_keep_recording(outcome: str, actions, unheard: bool = False) -> bool:
    """Consent is a one-way latch: any "declined" set_outcome during the call forbids
    keeping the audio, even if the final outcome differs. `unheard`: the call ended
    before the model answered the shop's last words, so a refusal may be missing."""
    if unheard:
        return False
    # phone.actions are {"name", "input"} dicts (the shape build_result reads).
    declined = any(
        a.get("name") == "set_outcome" and (a.get("input") or {}).get("outcome") == "declined"
        for a in actions
    )
    return outcome in _KEEP_OUTCOMES and not declined

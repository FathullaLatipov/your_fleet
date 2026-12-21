"""FastAPI intake: the backend dispatches call jobs here."""

import asyncio
import hmac
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from voice_service.config import Settings
from voice_service.jobs import Job, JobStore, worker


class CallIn(BaseModel):
    call_id: str
    phone_e164: str
    context: dict
    callback_url: str
    record: bool = False
    lang: str = "en"


def create_app(settings: Settings | None = None, start_worker: bool = True) -> FastAPI:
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

    return app

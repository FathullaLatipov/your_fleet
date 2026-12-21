"""In-memory job store and the single dial worker (one SIP device: one call at a time)."""

import asyncio
import logging
from dataclasses import dataclass, field

from voice_service import callback, edge_client
from voice_service.config import Settings

log = logging.getLogger(__name__)

# Grace beyond phone_max_call_s for the session to finalize (close STT/TTS, POST the
# result) before the worker gives up waiting and dials the next job anyway.
FINALIZE_MARGIN_S = 30.0

FAILED_RESULT = {
    "outcome": "failed",
    "transcript": [],
    "costs": {"llm_usd": 0.0, "tts_chars": 0, "stt_usd": 0.0},
}


@dataclass
class Job:
    call_id: str
    phone: str  # personal data: never log
    context: dict
    callback_url: str
    record: bool
    lang: str


@dataclass
class JobStore:
    jobs: dict[str, Job] = field(default_factory=dict)
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    # Per call: set by the WS /stream session when it finalizes, awaited by the worker so
    # one SIP device dials only one call at a time.
    done: dict[str, asyncio.Event] = field(default_factory=dict)

    def add(self, job: Job) -> None:
        self.jobs[job.call_id] = job
        self.done[job.call_id] = asyncio.Event()
        self.queue.put_nowait(job.call_id)

    def finish(self, call_id: str) -> None:
        """Signal that this call's session has finalized (idempotent)."""
        event = self.done.get(call_id)
        if event is not None:
            event.set()


async def process_next(store: JobStore, settings: Settings) -> None:
    """Dial the next queued job, then block until its WS session finalizes (one SIP device:
    one call at a time) before returning to dial the next. On a dial error POST a failed
    result and drop it; on a session that never finalizes, give up after a timeout."""
    call_id = await store.queue.get()
    job = store.jobs.get(call_id)
    if job is None:
        return
    try:
        await edge_client.dial(settings.edge_dial_url, job.call_id, job.phone)
    except Exception:
        log.warning("dial failed call_id=%s", call_id)
        store.jobs.pop(call_id, None)
        store.done.pop(call_id, None)
        try:
            token = settings.voice_service_token
            await callback.post_result(job.callback_url, token, FAILED_RESULT)
        except Exception:
            log.error("failed-result callback failed call_id=%s", call_id)
        return

    event = store.done.get(call_id)
    if event is not None:
        timeout = settings.phone_max_call_s + FINALIZE_MARGIN_S
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            log.warning("call did not finalize in time call_id=%s", call_id)
    store.jobs.pop(call_id, None)
    store.done.pop(call_id, None)


async def worker(store: JobStore, settings: Settings) -> None:
    while True:
        await process_next(store, settings)

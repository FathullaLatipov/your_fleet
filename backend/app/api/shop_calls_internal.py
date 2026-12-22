"""Internal callback API for the Node voice-service (Phase 2, async path).

The voice-service calls a shop, then POSTs the result here. This endpoint is
machine-to-machine: it authenticates with the shared `VOICE_SERVICE_TOKEN`
bearer (not a user session) and is hidden (404) while the feature flag is off.

A result settles one `WorkOrderCall`, writes a `WorkOrderQuote(+breakdown)` when
the shop quoted, re-ranks the work order's quotes, and (on the first quote) moves
the order to quote_received. Retried callbacks for an already-settled call are a
no-op, so a voice-service retry never double-inserts a quote.
"""
from __future__ import annotations

import hmac
import secrets
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import (
    Business,
    WorkOrder,
    WorkOrderCall,
    WorkOrderCallStatus,
    WorkOrderEvent,
    WorkOrderQuote,
    WorkOrderStatus,
    utcnow,
)
from app.services.shop_calling.discovery import _haversine_mi
from app.services.shop_calling.orchestrator import on_call_settled
from app.services.shop_calling.ranking import rank_quotes

router = APIRouter(prefix="/api/internal/shop-calls", tags=["internal"])

# Call outcomes the voice-service may report → our call-row status. Only
# "quoted" (with a total) produces a WorkOrderQuote.
_OUTCOME_STATUS = {
    "quoted": WorkOrderCallStatus.COMPLETED,
    "no_quote": WorkOrderCallStatus.COMPLETED,
    "declined": WorkOrderCallStatus.COMPLETED,
    "wrong_number": WorkOrderCallStatus.COMPLETED,
    "callback_requested": WorkOrderCallStatus.COMPLETED,
    "no_answer": WorkOrderCallStatus.NO_ANSWER,
    "busy": WorkOrderCallStatus.BUSY,
    "failed": WorkOrderCallStatus.FAILED,
}
_IN_FLIGHT = {WorkOrderCallStatus.QUEUED, WorkOrderCallStatus.DIALING}


def _require_enabled() -> None:
    if not get_settings().shop_call_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _require_voice_auth(authorization: str | None = Header(default=None)) -> None:
    """Constant-shape bearer check against the shared voice-service token."""
    expected = get_settings().voice_service_token
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    # Constant-time compare so a wrong token can't be recovered by timing.
    if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")


class ShopCallCosts(BaseModel):
    llm_usd: float | None = None
    tts_chars: int | None = None
    stt_usd: float | None = None


class ShopCallResultIn(BaseModel):
    outcome: str = Field(max_length=32)
    transcript: list | None = None
    breakdown: dict | None = None
    total_cents: int | None = Field(default=None, ge=0)
    eta_minutes: int | None = Field(default=None, ge=0)
    eta_text: str | None = Field(default=None, max_length=128)
    note: str | None = Field(default=None, max_length=2000)
    costs: ShopCallCosts | None = None
    recording_path: str | None = Field(default=None, max_length=255)
    voice: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=8)


def _sys_event(db: Session, wo: WorkOrder, note: str,
               from_status: WorkOrderStatus | None = None,
               to_status: WorkOrderStatus | None = None) -> None:
    db.add(WorkOrderEvent(
        work_order_id=wo.id, actor_id=None,
        from_status=from_status.value if from_status else None,
        to_status=to_status.value if to_status else None, note=note))


@router.post("/{call_id}/result")
def post_result(call_id: uuid.UUID, body: ShopCallResultIn,
                _flag: None = Depends(_require_enabled),
                _auth: None = Depends(_require_voice_auth),
                db: Session = Depends(get_db)):
    # Row-lock the call so two concurrent callbacks for it serialize: the second
    # blocks here until the first commits, then sees the terminal status and
    # no-ops. The unique index on work_order_call_id is the backstop.
    call = db.get(WorkOrderCall, call_id, with_for_update=True)
    if call is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Call not found")
    # Idempotent: a retried callback for an already-settled call does nothing.
    if call.status not in _IN_FLIGHT:
        return {"ok": True, "status": call.status.value, "noop": True}

    wo = db.get(WorkOrder, call.work_order_id)
    if wo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Work order not found")

    # Settle the call row.
    call.status = _OUTCOME_STATUS.get(body.outcome, WorkOrderCallStatus.COMPLETED)
    call.ended_at = utcnow()
    if body.transcript is not None:
        call.transcript = body.transcript
    call.outcome = {
        "outcome": body.outcome, "total_cents": body.total_cents,
        "eta_minutes": body.eta_minutes, "eta_text": body.eta_text,
        "note": body.note,
    }
    call.recording_path = body.recording_path
    call.voice = body.voice
    call.language = body.language
    if body.costs is not None:
        call.llm_usd = body.costs.llm_usd
        call.tts_chars = body.costs.tts_chars
        call.stt_usd = body.costs.stt_usd

    # A real quote lands when the shop quoted a total.
    if body.outcome == "quoted" and body.total_cents is not None:
        biz = db.get(Business, call.business_id) if call.business_id else None
        shop_name = (biz.name if biz else None) or "Shop"
        distance_mi = None
        if (biz is not None and biz.lat is not None and biz.lng is not None
                and wo.location_lat is not None and wo.location_lng is not None):
            distance_mi = round(_haversine_mi(
                float(wo.location_lat), float(wo.location_lng),
                float(biz.lat), float(biz.lng)), 1)
        quote = WorkOrderQuote(
            work_order_id=wo.id, business_id=call.business_id, shop_name=shop_name,
            price_cents=body.total_cents, eta=body.eta_text,
            eta_minutes=body.eta_minutes, distance_mi=distance_mi,
            work_order_call_id=call.id, note=body.note, breakdown=body.breakdown)
        db.add(quote)
        db.flush()
        if wo.status == WorkOrderStatus.LOOKING_FOR_SHOP:
            _sys_event(db, wo, note=f"Quote received from {shop_name}",
                       from_status=wo.status, to_status=WorkOrderStatus.QUOTE_RECEIVED)
            wo.status = WorkOrderStatus.QUOTE_RECEIVED
        # Re-rank every quote so far (idempotent; cheap).
        all_quotes = db.execute(
            select(WorkOrderQuote).where(WorkOrderQuote.work_order_id == wo.id)
        ).scalars().all()
        rank_quotes(all_quotes)
        wrote_quote = True
    else:
        wrote_quote = False

    db.commit()

    # Progressive shortlist: push/edit the driver's Telegram message as each
    # quote lands (web polls listQuotes, so it needs no push). Best-effort.
    if wrote_quote and wo.tg_chat_id:
        from app.services.telegram import notify_tg_quotes_ready
        ranked = db.execute(
            select(WorkOrderQuote).where(WorkOrderQuote.work_order_id == wo.id)
        ).scalars().all()
        ranked.sort(key=lambda q: (q.rank is None, q.rank or 0, q.created_at))
        try:
            notify_tg_quotes_ready(wo, ranked, client=None, db=db)
        except Exception:  # noqa: BLE001 - a notify hiccup must never fail the callback
            pass

    # Completion: when this was the last in-flight call, run the empty-path
    # fallback (radius-expand once, else manual list). The callback base for any
    # new calls must come from trusted config (never the request Host header).
    on_call_settled(db, call.work_order_id,
                    callback_base=get_settings().public_api_base)
    return {"ok": True, "status": call.status.value}


# --------------------------------------------------------- recording upload

MAX_CALL_RECORDING_BYTES = 25 * 1024 * 1024


def _media_dir() -> Path:
    d = Path(get_settings().media_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sniff_audio(head: bytes) -> tuple[str, str] | None:
    """Return (ext, content type) for WAV or MP3, else None."""
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3", "audio/mpeg"
    return None


@router.put("/{call_id}/recording")
async def put_recording(call_id: uuid.UUID, file: UploadFile,
                        _flag: None = Depends(_require_enabled),
                        _auth: None = Depends(_require_voice_auth),
                        db: Session = Depends(get_db)):
    """Store the recorded-call audio and set WorkOrderCall.recording_path. The
    voice-service omits this entirely when the shop objected and the partial
    recording was deleted — a settled call with no recording is normal."""
    call = db.get(WorkOrderCall, call_id)
    if call is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Call not found")
    data = await file.read(MAX_CALL_RECORDING_BYTES + 1)
    if len(data) > MAX_CALL_RECORDING_BYTES:
        raise HTTPException(413, "Recording exceeds the size limit")
    sniffed = _sniff_audio(data[:16])
    if sniffed is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Only WAV or MP3 audio is accepted")
    ext, _ctype = sniffed
    filename = f"call-{secrets.token_hex(16)}.{ext}"
    (_media_dir() / filename).write_bytes(data)
    call.recording_path = filename
    db.commit()
    return {"recording_path": filename}

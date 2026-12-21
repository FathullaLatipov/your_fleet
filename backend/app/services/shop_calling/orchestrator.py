"""Run the AI calls for a work order: discover shops, call each (sequentially),
store a WorkOrderCall + WorkOrderQuote per answer, rank the quotes, and move the
order to quote_received. Idempotent per work order.

System-driven, so status changes are written here with actor_id=None rather than
through the dispatcher helpers that require a User.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (
    WorkOrder,
    WorkOrderCall,
    WorkOrderCallStatus,
    WorkOrderEvent,
    WorkOrderQuote,
    WorkOrderStatus,
    utcnow,
)
from app.services.shop_calling.discovery import ensure_location, find_candidate_shops
from app.services.shop_calling.engine import CallContext, get_engine
from app.services.shop_calling.ranking import rank_quotes
from app.services.shop_calling.voice_client import VoiceDispatchError, dispatch_call


@dataclass
class QuoteRunSummary:
    called: int = 0
    answered: int = 0
    quotes: int = 0
    no_quotes: bool = False
    unresolved_location: bool = False
    candidates_without_answer: list = field(default_factory=list)


def _sys_event(db: Session, wo: WorkOrder, note: str,
               from_status: WorkOrderStatus | None = None,
               to_status: WorkOrderStatus | None = None) -> None:
    db.add(WorkOrderEvent(
        work_order_id=wo.id, actor_id=None,
        from_status=from_status.value if from_status else None,
        to_status=to_status.value if to_status else None, note=note))


def _notify_telegram(wo: WorkOrder, quotes: list[WorkOrderQuote],
                     no_answer: list[dict]) -> None:
    if not wo.tg_chat_id:
        return
    try:  # best-effort; the Telegram notifier is wired in Task 7
        from app.services.telegram import notify_tg_quotes_ready
        notify_tg_quotes_ready(wo, quotes, no_answer)
    except Exception:  # noqa: BLE001 - never fail the run on a notify hiccup
        pass


def run_quote_calls(db: Session, wo_id, *, max_shops: int | None = None,
                    notify: bool = True) -> QuoteRunSummary:
    settings = get_settings()
    # Row-lock the work order before the idempotency check so two concurrent
    # get-quotes (double-tap, two tabs, web + Telegram at once) serialize: the
    # second blocks here until the first commits, then sees its call rows and
    # bails — never a double dial. Matters most once real calls (Phase 2) cost
    # money and ring a shop twice.
    wo = db.get(WorkOrder, wo_id, with_for_update=True)
    if wo is None:
        raise ValueError("work order not found")

    if not ensure_location(db, wo):
        return QuoteRunSummary(unresolved_location=True)

    # Idempotency: if this order already has call rows, don't re-dial.
    existing = db.execute(
        select(WorkOrderCall).where(WorkOrderCall.work_order_id == wo.id)
    ).scalars().all()
    if existing:
        q_count = db.execute(
            select(WorkOrderQuote).where(WorkOrderQuote.work_order_id == wo.id)
        ).scalars().all()
        return QuoteRunSummary(called=len(existing), answered=len(q_count),
                               quotes=len(q_count), no_quotes=len(q_count) == 0)

    cap = max_shops or settings.shop_call_max_shops
    candidates = find_candidate_shops(db, wo, max_shops=cap)
    engine = get_engine(settings)

    quotes: list[WorkOrderQuote] = []
    no_answer: list[dict] = []
    answered = 0

    for cand in candidates:
        call = WorkOrderCall(
            work_order_id=wo.id, business_id=cand.business_id, phone=cand.phone,
            engine=settings.shop_call_engine, status=WorkOrderCallStatus.DIALING,
            started_at=utcnow())
        db.add(call)
        db.flush()
        ctx = CallContext(
            service_type=wo.service_type, description=wo.description,
            ai_analysis=wo.ai_analysis, language="en", city=None, state=None,
            shop_name=cand.name)
        outcome = engine.call_shop(cand.phone, ctx)
        call.ended_at = utcnow()
        call.transcript = outcome.transcript
        call.outcome = {
            "answered": outcome.answered, "price_cents": outcome.price_cents,
            "eta_minutes": outcome.eta_minutes, "eta_text": outcome.eta_text,
            "notes": outcome.notes,
        }
        call.llm_usd = outcome.llm_usd
        call.tts_chars = outcome.tts_chars

        if outcome.answered:
            call.status = WorkOrderCallStatus.COMPLETED
            quote = WorkOrderQuote(
                work_order_id=wo.id, business_id=cand.business_id,
                shop_name=cand.name, price_cents=outcome.price_cents,
                eta=outcome.eta_text, eta_minutes=outcome.eta_minutes,
                distance_mi=round(cand.distance_mi, 1),
                work_order_call_id=call.id, note=outcome.notes)
            db.add(quote)
            quotes.append(quote)
            answered += 1
            if wo.status == WorkOrderStatus.LOOKING_FOR_SHOP:
                _sys_event(db, wo, note=f"Quote received from {cand.name}",
                           from_status=wo.status, to_status=WorkOrderStatus.QUOTE_RECEIVED)
                wo.status = WorkOrderStatus.QUOTE_RECEIVED
        else:
            call.status = WorkOrderCallStatus.NO_ANSWER
            no_answer.append({"name": cand.name, "phone": cand.phone})

    if quotes:
        db.flush()
        rank_quotes(quotes)
    else:
        note = "AI calls reached no quotes. "
        if no_answer:
            note += "Call manually: " + "; ".join(
                f"{n['name']} {n['phone']}" for n in no_answer)
        else:
            note += "No matching shops found nearby."
        _sys_event(db, wo, note=note)

    db.commit()
    if notify:  # Telegram-initiated runs post via the live client themselves
        _notify_telegram(wo, quotes, no_answer)
    return QuoteRunSummary(
        called=len(candidates), answered=answered, quotes=len(quotes),
        no_quotes=len(quotes) == 0, unresolved_location=False,
        candidates_without_answer=no_answer)


# ------------------------------------------------- Phase 2: async (real) dialing

def _build_call_context(wo: WorkOrder, cand) -> dict:
    """The context the voice-service hands to Claude for this call. `questions`
    comes from the Gemini triage when present (None-safe), else empty."""
    questions: list = []
    if isinstance(wo.ai_analysis, dict):
        q = wo.ai_analysis.get("questions")
        if isinstance(q, list):
            questions = q
    svc = wo.service_type.value if hasattr(wo.service_type, "value") else str(wo.service_type)
    return {
        "service_type": svc,
        "description": wo.description,
        "ai_analysis": wo.ai_analysis,
        "shop_name": cand.name,
        "questions": questions,
    }


def dispatch_quote_calls(db: Session, wo_id, *, max_shops: int | None = None,
                         callback_base: str) -> QuoteRunSummary:
    """Async counterpart of run_quote_calls for the ringcentral engine: find
    candidate shops, create a QUEUED WorkOrderCall per shop not already called,
    and POST a call job to the voice-service for each. Results arrive later via
    the internal result callback. Row-locks the work order first (same as the
    inline path) so concurrent dispatches serialize. Returns a summary whose
    `called` is the number of jobs actually dispatched."""
    settings = get_settings()
    wo = db.get(WorkOrder, wo_id, with_for_update=True)
    if wo is None:
        raise ValueError("work order not found")
    if not ensure_location(db, wo):
        return QuoteRunSummary(unresolved_location=True)

    cap = max_shops or settings.shop_call_max_shops
    candidates = find_candidate_shops(db, wo, max_shops=cap)
    already = set(db.execute(
        select(WorkOrderCall.business_id).where(WorkOrderCall.work_order_id == wo.id)
    ).scalars().all())
    base = callback_base.rstrip("/")

    dispatched = 0
    for cand in candidates:
        if cand.business_id in already:
            continue
        call = WorkOrderCall(
            work_order_id=wo.id, business_id=cand.business_id, phone=cand.phone,
            engine="ringcentral", status=WorkOrderCallStatus.QUEUED)
        db.add(call)
        db.flush()
        callback_url = f"{base}/api/internal/shop-calls/{call.id}/result"
        try:
            dispatch_call(call_id=str(call.id), phone=cand.phone,
                          context=_build_call_context(wo, cand),
                          callback_url=callback_url, settings=settings)
            dispatched += 1
        except VoiceDispatchError:
            call.status = WorkOrderCallStatus.FAILED
            call.ended_at = utcnow()

    db.commit()
    return QuoteRunSummary(called=dispatched, no_quotes=True)

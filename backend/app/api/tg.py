"""Telegram Mini App (Web App) endpoints for driver PTI.

Authenticated by the Telegram WebApp `initData` signature (HMAC with the bot
token), not a JWT — the mini app runs inside Telegram, outside our login.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import threading
import uuid
from dataclasses import replace
from datetime import timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config import get_settings
from app.db import SessionLocal, get_db
from app.models import (
    FleetDriver,
    InspectionDefect,
    PreTripInspection,
    PtiToken,
    TelegramLink,
    Trailer,
    Vehicle,
    utcnow,
)
from app.services import gemini
from app.services import telegram as tg
from app.services.pti import Verdict, pti_verdict, verdict_body

router = APIRouter(prefix="/api/tg", tags=["telegram-webapp"])
log = logging.getLogger(__name__)

# Item standing in for "found an issue" answered with no part flagged.
DRIVER_REPORT_KEY = "__driver_report__"
MAX_PHOTOS = 60
MAX_PHOTO_BYTES = 8_000_000
MAX_VIDEO_BYTES = 50_000_000  # one walk-around clip uploaded in the mini-app
# (the Vercel rewrite proxy passes bodies this large through to the VPS — the
# ~4.5 MB cap is only for Vercel serverless functions, not external rewrites).


def _video_ext(head: bytes) -> str | None:
    """Return a safe video extension if `head` is a real video container, else
    None. Keeps non-video uploads (and anything script-bearing) off disk."""
    if head[4:8] == b"ftyp":  # ISO base media: mp4 / mov / m4v
        return "mov" if head[8:12] == b"qt  " else "mp4"
    if head[:4] == b"\x1aE\xdf\xa3":  # Matroska / WebM
        return "webm"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi"
    return None


def _match_one(db: Session, model, owner_id, unit: str):
    """Find the single fleet record (truck/trailer) whose unit matches what the
    driver typed, case-insensitively, within this carrier. None if no/ambiguous."""
    if not unit:
        return None
    rows = db.execute(select(model).where(
        model.owner_user_id == owner_id,
        func.lower(model.unit_number) == unit.lower())).scalars().all()
    return rows[0] if len(rows) == 1 else None


def _image_ext(head: bytes) -> str | None:
    """Return a safe extension if `head` is a real raster image, else None.
    SVG/HTML and anything script-bearing have no binary signature and are
    rejected, so a stored file can never be served as active content."""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


class Ctx:
    """Resolved caller: which carrier, which chat, the driver's name, and the
    token row (when opened via a tokenized link) so /submit can mark it used."""

    def __init__(self, owner_user_id, chat_id, driver_name, token, tg_user_id=None):
        self.owner_user_id = owner_user_id
        self.chat_id = chat_id
        self.driver_name = driver_name
        self.token = token
        self.tg_user_id = tg_user_id  # who started the inspection (video sender binding)


def _driver(init_data: str, db: Session) -> TelegramLink:
    u = tg.validate_init_data(init_data)
    if u is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid Telegram session")
    link = db.execute(
        select(TelegramLink).where(TelegramLink.chat_id == u["id"])
    ).scalar_one_or_none()
    if link is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not_linked")
    return link


def _resolve(db: Session, t: str | None, init_data: str | None) -> Ctx:
    """Authorize the caller by a one-time link token (group + private) or, when
    there's no token, by the Telegram WebApp initData (legacy private entry)."""
    if t:
        tok = db.execute(select(PtiToken).where(PtiToken.token == t)).scalar_one_or_none()
        if tok is None or tok.used_at is not None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or used inspection link")
        exp = tok.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < utcnow():
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "This inspection link has expired")
        return Ctx(tok.owner_user_id, tok.chat_id, tok.driver_name, tok, tok.tg_user_id)
    link = _driver(init_data or "", db)
    # A private link's chat_id is the driver's own Telegram user id, so it doubles
    # as the sender id for binding the walk-around video.
    return Ctx(link.owner_user_id, link.chat_id, link.driver_name, None, link.chat_id)


@router.post("/context")
def context(t: str | None = Form(None), init_data: str | None = Form(None),
            db: Session = Depends(get_db)):
    ctx = _resolve(db, t, init_data)
    trucks = db.execute(
        select(Vehicle).where(Vehicle.owner_user_id == ctx.owner_user_id)
        .order_by(Vehicle.unit_number)
    ).scalars().all()
    trailers = db.execute(
        select(Trailer).where(Trailer.owner_user_id == ctx.owner_user_id)
        .order_by(Trailer.unit_number)
    ).scalars().all()
    return {
        "driver_name": ctx.driver_name,
        "checklist": [{"key": i["key"], "label": i["label"], "desc": i.get("desc", ""),
                       "example": f"/pti/{i['key']}.webp"} for i in tg.PTI_ITEMS],
        "trucks": [{"id": str(v.id), "unit_number": v.unit_number} for v in trucks],
        "trailers": [{"id": str(t_.id), "unit_number": t_.unit_number} for t_ in trailers],
    }


def report_sig(pti_id) -> str:
    """Unguessable signature for a read-only report link, so only the URL the bot
    posted can open it (no enumeration). Derived from the server secret with a
    domain-separation tag so a report signature can't be repurposed as a JWT."""
    secret = get_settings().jwt_secret
    if not secret:
        raise RuntimeError("jwt_secret is not configured")
    key = hmac.new(secret.encode(), b"pti-report", hashlib.sha256).digest()
    return hmac.new(key, str(pti_id).encode(), hashlib.sha256).hexdigest()[:32]


def _result_link(pti_id, unit: str | None, driver: str | None,
                 itype: str) -> tuple[str, str]:
    """(summary line, read-only report URL) for a result posted to the chat."""
    base = get_settings().frontend_url.rstrip("/")
    url = f"{base}/tg/report?id={pti_id}&k={report_sig(pti_id)}"
    label = "Post-trip" if itype == "post" else "Pre-trip"
    # The message is sent with parse_mode=HTML; escape every value that came
    # from a driver (name) or free-form field so it can't inject markup.
    who = f" · {html.escape(driver)}" if driver else ""
    where = f" — Unit #{html.escape(unit)}" if unit else ""
    return f"<b>{label} inspection done</b>{where}{who}", url


def _ack(chat_id: int) -> None:
    """Background: tell the chat the inspection arrived. Never raises — a failing
    background task would stop finalize_pti, queued behind it, from running."""
    try:
        tg.send_analyzing_ack(tg.make_client(), chat_id)
    except Exception as e:
        log.warning("PTI ack failed: %s", type(e).__name__)


AI_PHOTOS_PER_ITEM = 3
_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


def _fill_photo_ai(pti: PreTripInspection) -> bool:
    """Ask Gemini about each photographed item and attach its read to
    `items[].ai`. True if Gemini was reached, even if it could use none of the
    photos: those parts stay unconfirmed. False (outage, or nothing to send)
    means only the driver's checklist is left."""
    media_root = Path(get_settings().media_dir)
    # Prompt labels come from our checklist only: the stored label is client
    # text and could steer the model that now gates the verdict.
    labels = {p["key"]: p["label"] for p in tg.PTI_ITEMS}
    reached = attached = False
    for it in pti.items or []:
        if it.get("status") == "defect":  # driver already flagged it
            continue
        label = labels.get(it.get("key"), "truck part")
        reads = []
        for rel in (it.get("photos") or [])[:AI_PHOTOS_PER_ITEM]:
            fpath = media_root / rel.replace("/media/", "", 1)
            try:
                content = fpath.read_bytes()
            except OSError:
                continue
            mime = _MIME.get(fpath.suffix.lower().lstrip("."), "image/jpeg")
            try:
                res = gemini.analyze_photo(content, label, mime)
            except gemini.GeminiUnavailable as e:
                log.warning("PTI photo review unavailable for %s: %s",
                            pti.id, type(e).__name__)
                continue
            except Exception as e:  # one bad call must not discard the other reads
                log.error("PTI photo review failed for %s: %s", pti.id, type(e).__name__)
                continue
            reached = True
            if res is not None:
                reads.append(res)
        # Keep the verdict even when it's clean, so the manager can see the
        # photo was actually reviewed (a defect is still only a suggestion).
        if reads:
            # Any photo can show a defect (the worst one describes it), and any
            # photo can confirm the part.
            defects = [r for r in reads if r.get("defect")]
            worst = next((r for r in defects if r.get("severity") == "major"),
                         (defects or reads)[0])
            it["ai"] = {**worst, "matches": any(r.get("matches") for r in reads)}
            attached = True
    if attached:
        flag_modified(pti, "items")
    return reached


_VIDEO_MIME = {"mp4": "video/mp4", "mov": "video/quicktime",
               "webm": "video/webm", "avi": "video/x-msvideo"}


def _fill_video_ai(pti: PreTripInspection) -> bool:
    """Have Gemini review the walk-around clip against the checklist and attach
    its reads to `items[].ai`. True if Gemini was reached, even if it could not
    use the clip: then every part stays unconfirmed."""
    if not pti.video_path:
        return False
    fpath = Path(get_settings().media_dir) / pti.video_path.replace("/media/", "", 1)
    try:
        content = fpath.read_bytes()
    except OSError:
        return False
    mime = _VIDEO_MIME.get(fpath.suffix.lower().lstrip("."), "video/mp4")
    try:
        findings = gemini.analyze_video(content, tg.PTI_ITEMS, mime)
    except gemini.GeminiUnavailable as e:
        log.warning("PTI video review unavailable for %s: %s", pti.id, type(e).__name__)
        return False
    if findings is None:
        return True
    # Build the full checklist so the report shows every part; attach the AI
    # read where Gemini had one. Status stays "ok" — a defect is only a
    # suggestion until the manager confirms it (same as photo mode). Parts the
    # driver already reported keep their status and note.
    existing = {it.get("key"): it for it in (pti.items or [])}
    items = []
    for part in tg.PTI_ITEMS:
        entry = existing.pop(part["key"], None) or _blank_item(part)
        f = findings.get(part["key"])
        if f is not None:
            entry["ai"] = f
        items.append(entry)
    pti.items = items + list(existing.values())
    flag_modified(pti, "items")
    return True


def _blank_item(part: dict) -> dict:
    return {"key": part["key"], "label": part["label"],
            "status": "ok", "note": "", "photos": []}


def _verdict(pti: PreTripInspection, ai_ran: bool) -> Verdict:
    mode = "video" if pti.mode == "video" else "photo"
    items = pti.items or []
    if mode == "video":
        # A walk-around has no per-part checklist from the driver: an unlisted
        # part is one they didn't flag. Without this an AI outage would ask for
        # all ten parts again; with an AI run they still need a confirming read.
        present = {it.get("key") for it in items}
        items = items + [_blank_item(p) for p in tg.PTI_ITEMS if p["key"] not in present]
    return pti_verdict(items, mode, ai_ran, required_items=tg.PTI_ITEMS)


# Inspections already finalized by this process, so a re-sent walk-around clip
# can't post twice. In memory on purpose (no migration): each inspection is
# finalized by one process (API for the submit, bot for a chat clip). A restart
# forgets it, but the triggers don't come back: a submit happens once, and the
# bot only takes a clip for an inspection that has none yet.
_finalized: set = set()
_finalized_lock = threading.Lock()  # callers run on worker threads


# Telegram rejects a longer message (4096) and post_result swallows the error,
# which would silently drop the verdict.
_MESSAGE_CAP = 4000
_CUT_MARKER = "… full details in the report."


def _tg_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2  # Telegram counts UTF-16 units


def _cap_message(text: str, keep_last: int) -> str:
    """Drop whole lines (never splitting a tag or entity) until `text` fits,
    keeping the last `keep_last` lines."""
    if _tg_len(text) <= _MESSAGE_CAP:
        return text
    lines = text.split("\n")
    head, tail = lines[:-keep_last], lines[-keep_last:]
    room = _MESSAGE_CAP - _tg_len("\n".join(["", *tail, _CUT_MARKER]))
    kept: list[str] = []
    for line in head:
        room -= _tg_len(line) + 1
        if room < 0:
            break
        kept.append(line)
    return "\n".join([*kept, *tail, _CUT_MARKER])


def finalize_pti(pti_id) -> None:
    """Background: AI-review an inspection, store the gated verdict and post it
    to the chat. At most once per inspection."""
    with SessionLocal() as db:
        pti = db.get(PreTripInspection, pti_id)
        if pti is None:
            return
        # A plain value: after a failed commit, reading pti.id raises.
        key = pti.id
        with _finalized_lock:
            if key in _finalized:
                return
            _finalized.add(key)
        try:
            ai_ran = review_crashed = False
            if gemini.is_configured():
                fill = _fill_video_ai if pti.mode == "video" else _fill_photo_ai
                try:
                    ai_ran = fill(pti)
                except Exception as e:  # never leave the driver without a verdict
                    review_crashed = True
                    log.error("PTI AI review failed for %s: %s", key, type(e).__name__)
            v = _verdict(pti, ai_ran)
            # An outage falls back to the driver's checklist; a crash in the
            # review is our bug, so it must not let an unverified inspection pass.
            if review_crashed and v.result != "fail":
                parts = [p["label"] for p in tg.PTI_ITEMS]
                v = replace(v, result="fail", uncaptured=parts, defect_count=len(parts))
            # The sweep may have expired this row during the review. Lock it and
            # settle it only while it is still pending (no db.refresh: that would
            # drop the AI findings held on `pti`).
            current = db.scalar(select(PreTripInspection.result)
                                .where(PreTripInspection.id == key).with_for_update())
            if current != "pending":
                db.rollback()
                return  # expiry is silent: nothing to post either
            pti.result, pti.defect_count = v.result, v.defect_count
            db.commit()
        except Exception:
            with _finalized_lock:
                _finalized.discard(key)  # nothing was posted: allow a retry
            raise
        if not pti.chat_id:
            return
        try:
            summary, url = _result_link(pti.id, pti.unit_number, pti.driver_name,
                                        pti.inspection_type)
            # Always keep the DOT caveat (1 line, 2 without AI) and the summary.
            text = _cap_message(f"{verdict_body(v)}\n{summary}", 2 if v.ai_ran else 3)
            tg.post_result(tg.make_client(), pti.chat_id, text, url)
        except Exception as e:
            log.error("PTI verdict post failed for %s: %s", key, type(e).__name__)


def _float(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if -90 <= f <= 180 else None  # loose world bounds; None otherwise


@router.post("/submit")
async def submit(background: BackgroundTasks,
                 t: str | None = Form(None), init_data: str | None = Form(None),
                 payload: str = Form(...),
                 photos: list[UploadFile] = File(default=[]),
                 video: UploadFile | None = File(None),
                 db: Session = Depends(get_db)):
    ctx = _resolve(db, t, init_data)
    try:
        data = json.loads(payload)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Bad payload")

    # The driver types the unit numbers; we match them to the fleet. An explicit
    # id (legacy web entry) still wins when present.
    truck_unit = "".join(c for c in str(data.get("truck_unit") or "")[:32] if c >= " ").strip()
    trailer_unit_in = "".join(c for c in str(data.get("trailer_unit") or "")[:32] if c >= " ").strip()

    vehicle = None
    vid = data.get("vehicle_id")
    if vid:
        try:
            vehicle = db.get(Vehicle, uuid.UUID(str(vid)))
        except ValueError:
            vehicle = None
        if vehicle is None or vehicle.owner_user_id != ctx.owner_user_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Truck not found")
    elif truck_unit:
        vehicle = _match_one(db, Vehicle, ctx.owner_user_id, truck_unit)

    trailer = None
    tid = data.get("trailer_id")
    if tid:
        try:
            trailer = db.get(Trailer, uuid.UUID(str(tid)))
        except ValueError:
            trailer = None
        if trailer is None or trailer.owner_user_id != ctx.owner_user_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Trailer not found")
    elif trailer_unit_in:
        trailer = _match_one(db, Trailer, ctx.owner_user_id, trailer_unit_in)

    # Driver-entered name: drop control chars and angle brackets (defense in depth
    # — it's also HTML-escaped wherever it's rendered), then fall back to the link.
    raw_name = "".join(c for c in str(data.get("driver_name") or "")[:128]
                       if c >= " " and c not in "<>").strip()
    driver_name = raw_name or ctx.driver_name
    driver = None
    if raw_name:
        hits = db.execute(select(FleetDriver).where(
            FleetDriver.owner_user_id == ctx.owner_user_id,
            func.lower(FleetDriver.name) == raw_name.lower())).scalars().all()
        driver = hits[0] if len(hits) == 1 else None
    lat, lng = _float(data.get("lat")), _float(data.get("lng"))

    norm = []
    for it in (data.get("items") or []):
        status_ = it.get("status")
        status_ = status_ if status_ in ("ok", "defect", "skipped") else "ok"
        norm.append({
            "key": str(it.get("key"))[:32], "label": str(it.get("label"))[:64],
            "status": status_, "note": (str(it.get("note"))[:500] if it.get("note") else ""),
            "photos": [],
        })
    defects = [i for i in norm if i["status"] == "defect"]
    # The driver's own answer, for the response only: the stored verdict stays
    # "pending" until finalize_pti has run the gate.
    provisional = "fail" if (defects or data.get("overall") == "found_issue") else "pass"
    # "Found an issue" with no defect flagged must still be recorded and fail. Added after
    # `defects`, so it opens no defect on the truck.
    if (data.get("overall") == "found_issue"
            and not any(i["status"] == "defect" for i in norm)):
        norm.append({"key": DRIVER_REPORT_KEY, "label": "Driver report", "status": "defect",
                     "note": "Driver reported an issue.", "photos": []})

    pti = PreTripInspection(
        owner_user_id=ctx.owner_user_id, vehicle_id=vehicle.id if vehicle else None,
        unit_number=(vehicle.unit_number if vehicle else truck_unit) or None,
        driver_name=driver_name,
        chat_id=ctx.chat_id, tg_user_id=ctx.tg_user_id,
        inspection_type="post" if data.get("inspection_type") == "post" else "pre",
        mode="video" if data.get("mode") == "video" else "photo",
        trailer_id=trailer.id if trailer else None,
        trailer_unit=(trailer.unit_number if trailer else trailer_unit_in) or None,
        lat=lat, lng=lng,
        location_label=(str(data.get("location_label"))[:128] if data.get("location_label") else None),
        result="pending", defect_count=0, items=norm, performed_at=utcnow(),
    )
    db.add(pti)
    db.flush()  # need pti.id for the photo directory

    by_key = {i["key"]: i for i in norm}
    media = Path(get_settings().media_dir) / "pti" / str(pti.id)
    saved = 0
    # Every part counts toward the cap, so a flood of junk parts is bounded.
    for part in photos[:MAX_PHOTOS]:
        # Bounded read: never pull more than the limit into memory.
        content = await part.read(MAX_PHOTO_BYTES + 1)
        if not content or len(content) > MAX_PHOTO_BYTES:
            continue
        ext = _image_ext(content[:16])
        if ext is None:
            continue  # not a real image — reject (no HTML/SVG/script on disk)
        # Server-generated name + validated extension; the client filename is
        # only used to route the photo to its checklist item.
        item_key = (part.filename or "").split("__", 1)[0]
        name = f"{uuid.uuid4().hex}.{ext}"
        media.mkdir(parents=True, exist_ok=True)
        (media / name).write_bytes(content)
        rel = f"/media/pti/{pti.id}/{name}"
        if item_key in by_key:
            by_key[item_key]["photos"].append(rel)
        saved += 1
    flag_modified(pti, "items")  # nested photo lists changed in place

    # One walk-around video (video mode). Bounded read + container sniff so only a
    # real video lands on disk.
    if video is not None:
        vcontent = await video.read(MAX_VIDEO_BYTES + 1)
        if vcontent and len(vcontent) <= MAX_VIDEO_BYTES:
            vext = _video_ext(vcontent[:16])
            if vext:
                media.mkdir(parents=True, exist_ok=True)
                vname = f"{uuid.uuid4().hex}.{vext}"
                (media / vname).write_bytes(vcontent)
                pti.video_path = f"/media/pti/{pti.id}/{vname}"

    # Connect what the driver named: hook the trailer to the truck and the driver
    # to the truck when each matched one record (reversible in the fleet app).
    if vehicle is not None and trailer is not None and trailer.assigned_vehicle_id != vehicle.id:
        trailer.assigned_vehicle_id = vehicle.id
    if driver is not None and vehicle is not None and driver.assigned_vehicle_id != vehicle.id:
        driver.assigned_vehicle_id = vehicle.id

    if vehicle is not None:
        for d in defects:
            db.add(InspectionDefect(
                vehicle_id=vehicle.id, source="telegram_pti", pti_id=pti.id,
                defect_type=d["label"][:64], comment=d.get("note") or None, severity="major"))
    if ctx.token is not None:
        ctx.token.used_at = utcnow()  # one-time: spend the link
    db.commit()
    # The AI review and the verdict post happen in finalize_pti, off the request
    # path. It runs with or without Gemini, so it is not gated on the key.
    # A video-mode inspection that's still waiting for its clip defers this —
    # the bot finalizes it once the driver sends the walk-around video.
    awaiting_video = pti.mode == "video" and pti.video_path is None
    if not awaiting_video:
        if ctx.chat_id:
            background.add_task(_ack, ctx.chat_id)
        background.add_task(finalize_pti, pti.id)
    # result/defects are the driver's own flags; the gated verdict follows in chat.
    return {"ok": True, "result": provisional, "defects": len(defects), "photos": saved,
            "awaiting_video": awaiting_video, "analyzing": gemini.is_configured()}


@router.get("/report/{pti_id}")
def report(pti_id: str, k: str, db: Session = Depends(get_db)):
    """Read-only inspection report opened from the link the bot posts to the chat.
    No login — authorized by the unguessable signature `k` bound to the id."""
    try:
        pid = uuid.UUID(pti_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    if not hmac.compare_digest(k or "", report_sig(pid)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Bad link")
    pti = db.get(PreTripInspection, pid)
    if pti is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return {
        "unit_number": pti.unit_number,
        "trailer_unit": pti.trailer_unit,
        "driver_name": pti.driver_name,
        "inspection_type": pti.inspection_type,
        "mode": pti.mode,
        "result": pti.result,
        "defect_count": pti.defect_count,
        "performed_at": pti.performed_at.isoformat() if pti.performed_at else None,
        "lat": pti.lat, "lng": pti.lng, "location_label": pti.location_label,
        "video_path": pti.video_path,
        "items": pti.items or [],
    }

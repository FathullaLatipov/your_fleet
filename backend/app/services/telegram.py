"""Shared Telegram bot for driver pre-trip inspections (PTI/DVIR).

One bot serves every carrier; a driver links their chat with a per-company
code (/start <code>), then runs a checklist with /pti. Failed items are saved
as InspectionDefect rows so they surface on the truck in YourFleet.

Transport is long-polling (getUpdates) from a worker — no public webhook/HTTPS
needed. Conversation state is kept in memory in the worker; a completed PTI is
persisted. The HTTP layer is a thin wrapper so the flow can be unit-tested.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import DriverLinkCode, PreTripInspection, PtiToken, TelegramLink, utcnow
from app.services import gemini

API = "https://api.telegram.org"
log = logging.getLogger(__name__)

TOKEN_TTL = timedelta(hours=3)

# A driver finishes a video-mode inspection in the mini-app (no file), then sends
# the walk-around clip to this chat; we attach it to that chat's most recent
# inspection still waiting for a video, within this window.
VIDEO_TTL = timedelta(minutes=30)
# Telegram's cloud Bot API only lets a bot download files up to 20 MB. Bigger
# needs a self-hosted Bot API server; until then, ask for a shorter clip.
MAX_TG_VIDEO_BYTES = 20_000_000

# The guided walk-around checklist, in circular walk-around order: cab, front,
# down the driver (left) side front-to-back, around the rear, up the passenger
# (right) side back-to-front. Each step carries a short instruction and a real
# reference photo (served from the frontend at /pti/<key>.webp) so the driver
# sees what a good photo looks like. Keep `label` <= 64 chars — it becomes
# InspectionDefect.defect_type when the driver flags the item.
PTI_ITEMS: list[dict] = [
    {"key": "gauges", "label": "In-cab gauges",
     "desc": "Dash with the engine running — air pressure, oil, warning lights all clear."},
    {"key": "front", "label": "Front of truck",
     "desc": "Bumper to windshield, with headlights and signals on."},
    {"key": "driver_tractor", "label": "Driver side of tractor",
     "desc": "The whole left side of the cab — doors, steps, fuel tank, mirrors."},
    {"key": "left_steer", "label": "Left steer tire",
     "desc": "Front-left tire and wheel — tread, sidewall, and lug nuts."},
    {"key": "left_drive", "label": "Left drive tires",
     "desc": "Both rear tractor tires on the left — no flats, no cuts."},
    {"key": "left_trailer", "label": "Left trailer tires",
     "desc": "The trailer tires on the left side — tread and inflation."},
    {"key": "rear_trailer", "label": "Rear of trailer",
     "desc": "Doors, lights, bumper and license plate at the back."},
    {"key": "right_trailer", "label": "Right trailer tires",
     "desc": "The trailer tires on the right side — tread and inflation."},
    {"key": "right_drive", "label": "Right drive tires",
     "desc": "Both rear tractor tires on the right — no flats, no cuts."},
    {"key": "right_steer", "label": "Right steer tire",
     "desc": "Front-right tire and wheel — tread, sidewall, and lug nuts."},
]


class TelegramClient:
    def __init__(self, token: str):
        self._token = token
        self._http = httpx.Client(base_url=f"{API}/bot{token}", timeout=65)

    def _call(self, method: str, payload: dict) -> dict:
        r = self._http.post(f"/{method}", json=payload)
        r.raise_for_status()
        return r.json()

    def get_updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload).get("result", [])

    def send_message(self, chat_id: int, text: str,
                     buttons: list[tuple[str, str]] | None = None) -> None:
        payload: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]
            }
        self._call("sendMessage", payload)

    def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        try:
            self._call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text})
        except httpx.HTTPError:
            pass

    def get_file(self, file_id: str) -> dict | None:
        """Resolve a file_id to a downloadable file_path (getFile). None on error."""
        try:
            return self._call("getFile", {"file_id": file_id}).get("result")
        except httpx.HTTPError:
            return None

    def download_file(self, file_path: str) -> bytes:
        """Download the bytes Telegram stored for a file_path. b'' on error.
        Telegram caps bot downloads at 20 MB, so this is already bounded."""
        try:
            r = httpx.get(f"{API}/file/bot{self._token}/{file_path}", timeout=65)
            r.raise_for_status()
            return r.content
        except httpx.HTTPError:
            return b""

    def send_webapp_button(self, chat_id: int, text: str, button_text: str, url: str) -> None:
        self._call("sendMessage", {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [[{"text": button_text, "web_app": {"url": url}}]]},
        })

    def send_link_button(self, chat_id: int, text: str, button_text: str, url: str) -> None:
        """A plain URL button — opens in Telegram's in-app browser. Works in group
        chats, where a web_app button won't open for every member."""
        self._call("sendMessage", {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": [[{"text": button_text, "url": url}]]},
        })

    def set_menu_button(self, text: str, url: str) -> None:
        try:
            self._call("setChatMenuButton", {
                "menu_button": {"type": "web_app", "text": text, "web_app": {"url": url}}})
        except httpx.HTTPError:
            pass

    def send_inline(self, chat_id: int, text: str, rows: list[list[dict]]) -> int | None:
        """Send a message with an arbitrary inline keyboard. Each button dict is a
        Telegram InlineKeyboardButton, e.g. {"text": "...", "callback_data": "..."}
        or {"text": "...", "web_app": {"url": "..."}}. Returns the new message id."""
        res = self._call("sendMessage", {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": rows},
        })
        return (res or {}).get("result", {}).get("message_id")

    def edit_inline(self, chat_id: int, message_id: int, text: str,
                    rows: list[list[dict]]) -> None:
        """Edit an existing inline-keyboard message in place (progressive
        shortlist). Best-effort: a Telegram hiccup must never fail the caller."""
        try:
            self._call("editMessageText", {
                "chat_id": chat_id, "message_id": message_id, "text": text,
                "parse_mode": "HTML", "disable_web_page_preview": True,
                "reply_markup": {"inline_keyboard": rows},
            })
        except httpx.HTTPError:
            pass


HELP = ("👋 This is the YourFleet driver bot.\n\n"
        "• <b>/start &lt;code&gt;</b> — connect to your carrier (ask dispatch for the code)\n"
        "• <b>/pti</b> — open your pre-trip inspection\n"
        "• <b>/request</b> — report a breakdown / request shop service")


def _link(db: Session, chat_id: int, code: str, tg_name: str, tg_username: str | None) -> TelegramLink | None:
    row = db.execute(select(DriverLinkCode).where(DriverLinkCode.code == code.strip())).scalar_one_or_none()
    if row is None:
        return None
    if row.expires_at is not None:
        exp = row.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < utcnow():
            return None
    # Single-use: once a chat claims a code, only that chat may reuse it.
    if row.used_by_chat_id is not None and row.used_by_chat_id != chat_id:
        return None
    name = (row.driver_name or tg_name or "Driver").strip()
    link = db.execute(select(TelegramLink).where(TelegramLink.chat_id == chat_id)).scalar_one_or_none()
    if link is None:
        link = TelegramLink(chat_id=chat_id)
        db.add(link)
    link.owner_user_id = row.owner_user_id
    link.driver_id = row.driver_id
    link.driver_name = name
    link.telegram_username = tg_username
    link.linked_at = utcnow()
    row.used_at = row.used_at or utcnow()
    row.used_by_chat_id = chat_id
    db.commit()
    return link


def _video_from_message(msg: dict) -> dict | None:
    """The video the driver sent, whether as a compressed video or an
    uncompressed document with a video mime. None if the message has neither."""
    v = msg.get("video")
    if isinstance(v, dict) and v.get("file_id"):
        return v
    d = msg.get("document")
    if isinstance(d, dict) and d.get("file_id") and str(d.get("mime_type") or "").startswith("video/"):
        return d
    return None


def find_awaiting_video(db: Session, chat_id: int,
                        sender_id: int | None = None) -> PreTripInspection | None:
    """This chat's most recent video-mode inspection still waiting for its clip.
    When we know who sent the video, only match an inspection the same Telegram
    user started (or a legacy one with no recorded submitter), so in a group one
    driver's clip can't attach to another driver's report."""
    cutoff = utcnow() - VIDEO_TTL
    conds = [
        PreTripInspection.chat_id == chat_id,
        PreTripInspection.mode == "video",
        PreTripInspection.video_path.is_(None),
        PreTripInspection.created_at >= cutoff,
    ]
    if sender_id is not None:
        conds.append(or_(PreTripInspection.tg_user_id == sender_id,
                         PreTripInspection.tg_user_id.is_(None)))
    return db.execute(
        select(PreTripInspection).where(*conds)
        .order_by(PreTripInspection.created_at.desc())
    ).scalars().first()


def expire_stale_pending(db: Session, now: datetime | None = None) -> int:
    """Fail closed any inspection whose verdict never came (finalize_pti died, or
    the walk-around clip never arrived). Posts nothing; returns how many."""
    now = now or utcnow()
    ttl = timedelta(hours=get_settings().pti_pending_ttl_hours)
    stuck = timedelta(minutes=get_settings().pti_pending_stuck_minutes)
    mode, clip = PreTripInspection.mode, PreTripInspection.video_path
    expired = 0
    # Conditional UPDATEs, not load-and-mutate: Postgres re-checks "pending" under
    # the row lock, so a verdict finalize_pti commits meanwhile is never replaced.
    for which, cutoff in (((mode == "video") & clip.is_(None), now - ttl),
                          ((mode != "video") | clip.is_not(None), now - stuck)):
        expired += db.execute(
            update(PreTripInspection)
            .where(PreTripInspection.result == "pending", which,
                   PreTripInspection.performed_at < cutoff)
            .values(result="fail", defect_count=len(PTI_ITEMS))
            .execution_options(synchronize_session=False)
        ).rowcount
    db.commit()
    return expired


def attach_walkaround(pti: PreTripInspection, content: bytes) -> bool:
    """Store a downloaded clip on the shared media volume and point the
    inspection at it. Sniffs the container so only a real video lands on disk."""
    from app.api.tg import MAX_VIDEO_BYTES, _video_ext  # lazy: avoids import cycle
    if not content or len(content) > MAX_VIDEO_BYTES:
        return False
    ext = _video_ext(content[:16])
    if ext is None:
        return False
    media = Path(get_settings().media_dir) / "pti" / str(pti.id)
    media.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}.{ext}"
    (media / name).write_bytes(content)
    pti.video_path = f"/media/pti/{pti.id}/{name}"
    return True


def send_analyzing_ack(client: TelegramClient, chat_id: int) -> None:
    """Tell the chat the inspection is in and the verdict will follow. Best
    effort: it must never keep the verdict itself from being produced."""
    text = ("🔎 Analyzing your inspection…" if gemini.is_configured()
            else "📥 Inspection received.")
    try:
        client.send_message(chat_id, f"{text} The result will be posted here.")
    except httpx.HTTPError as e:
        log.warning("PTI ack failed: %s", type(e).__name__)


def _handle_video(db: Session, chat_id: int, vinfo: dict, client: TelegramClient,
                  sender_id: int | None = None) -> None:
    pti = find_awaiting_video(db, chat_id, sender_id)
    if pti is None:
        client.send_message(chat_id, "Thanks! I'm not waiting on a video right now. "
                            "Run <b>/pti</b>, choose Video, finish the steps, then send your clip here.")
        return
    size = vinfo.get("file_size") or 0
    if size and size > MAX_TG_VIDEO_BYTES:
        client.send_message(chat_id, "That clip is over 20 MB, which is the bot's limit. "
                            "Please send a shorter or lower-resolution video.")
        return
    f = client.get_file(vinfo["file_id"])
    file_path = (f or {}).get("file_path")
    if not file_path:
        client.send_message(chat_id, "I couldn't fetch that video from Telegram. Please send it again.")
        return
    if not attach_walkaround(pti, client.download_file(file_path)):
        client.send_message(chat_id, "That didn't look like a video I can store. Please send an MP4 or MOV clip.")
        return
    db.commit()  # finalize_pti reads the clip from its own session
    from app.api.tg import finalize_pti  # lazy: avoids import cycle
    send_analyzing_ack(client, chat_id)
    # The bot is one synchronous poll loop: review the clip off it.
    threading.Thread(target=finalize_pti, args=(pti.id,), daemon=True).start()


def _connected_menu(client: TelegramClient, chat_id: int, driver_name: str | None) -> None:
    """After connecting (or on /start in a connected chat), offer the two things a
    driver can do: run an inspection (Mini App) or request shop service (chat flow)."""
    who = f", {driver_name}" if driver_name else ""
    client.send_inline(
        chat_id,
        f"✅ Connected{who}! What do you need?",
        [[{"text": "🔧 Start inspection", "web_app": {"url": mini_app_url()}}],
         [{"text": "🛠 Request service", "callback_data": "req:start"}]],
    )


def handle_update(db: Session, states: dict, update: dict, client: TelegramClient) -> None:
    """Handle one Telegram update: connect a driver, launch the inspection Mini
    App, run the "request service" conversation, or receive a walk-around video.
    `states` holds in-progress service-request conversations, keyed by
    (chat_id, telegram_user_id)."""
    cb = update.get("callback_query")
    if cb:
        data = cb.get("data") or ""
        cmsg = cb.get("message") or {}
        chat_id = (cmsg.get("chat") or {}).get("id")
        sender_id = (cb.get("from") or {}).get("id")
        client.answer_callback(cb.get("id", ""))
        if chat_id is None:
            return
        if data == "req:start":
            _start_request(db, states, chat_id, sender_id, client)
        elif data in ("req:move:yes", "req:move:no"):
            _advance_request(db, states, chat_id, sender_id, client,
                             text="yes" if data.endswith("yes") else "no")
        elif data.startswith("wo:getquotes:"):
            _cb_get_quotes(db, chat_id, data.split(":", 2)[2], client)
        elif data.startswith("wo:accept:"):
            _cb_accept_quote(db, chat_id, data.split(":", 2)[2], client)
        return

    msg = update.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    sender_id = (msg.get("from") or {}).get("id")
    vinfo = _video_from_message(msg)
    if vinfo:
        _handle_video(db, chat_id, vinfo, client, sender_id)
        return
    text = (msg.get("text") or "").strip()
    frm = msg.get("from") or {}
    tg_name = ((frm.get("first_name") or "")
               + (f" {frm.get('last_name')}" if frm.get("last_name") else "")).strip()
    tg_username = frm.get("username")
    is_private = (msg.get("chat") or {}).get("type") == "private"

    if text.startswith("/"):
        cmd = text.split()[0].split("@", 1)[0]
        if cmd == "/start":
            parts = text.split(maxsplit=1)
            if len(parts) == 2 and parts[1].strip():
                link = _link(db, chat_id, parts[1], tg_name, tg_username)
                if link is None:
                    client.send_message(chat_id, "❌ That code is invalid or expired. Ask dispatch for a new one.")
                else:
                    _connected_menu(client, chat_id, link.driver_name)
            else:
                link = db.execute(
                    select(TelegramLink).where(TelegramLink.chat_id == chat_id)).scalar_one_or_none()
                if link is not None:
                    _connected_menu(client, chat_id, link.driver_name)
                else:
                    client.send_message(chat_id, HELP)
            return
        if cmd == "/cancel":
            if states.pop(_state_key(chat_id, sender_id), None) is not None:
                client.send_message(chat_id, "Okay, cancelled. Send /request to start over.")
            else:
                client.send_message(chat_id, "Nothing to cancel.")
            return
        if cmd == "/pti":
            link = db.execute(
                select(TelegramLink).where(TelegramLink.chat_id == chat_id)).scalar_one_or_none()
            if link is None:
                client.send_message(chat_id, "This chat is not connected yet. Send <b>/start &lt;code&gt;</b> (ask dispatch for the code).")
                return
            url = make_inspection_link(db, link, sender_id)
            if is_private:
                client.send_webapp_button(chat_id, "Tap below to start your inspection 👇",
                                          "🔧 Start inspection", url)
            else:
                client.send_link_button(chat_id, "Tap below to start your inspection 👇",
                                        "🔧 Start inspection", url)
            return
        if cmd == "/request":
            parts = text.split(maxsplit=1)
            _start_request(db, states, chat_id, sender_id, client,
                           initial_text=parts[1].strip() if len(parts) == 2 else "")
            return
        client.send_message(chat_id, HELP)
        return

    # Not a command: feed it into an in-progress service request, if any.
    if _state_key(chat_id, sender_id) in states:
        loc = msg.get("location")
        loc_tuple = None
        if isinstance(loc, dict) and loc.get("latitude") is not None:
            loc_tuple = (loc["latitude"], loc["longitude"])
        _advance_request(db, states, chat_id, sender_id, client,
                         text=text or (msg.get("caption") or ""),
                         photo_id=_photo_file_id(msg), location=loc_tuple)
        return

    client.send_message(chat_id, HELP)


# ---------------------------------------------------------------- request service
#
# A driver reports a breakdown in chat ("truck 101, left steer losing air") and
# the bot turns it into a work order, asking only for what's missing: which
# truck (if it can't recognize one), whether it can move, and where it is. The
# answer is geocoded + run through Gemini triage (same as the web form), and the
# booking confirmation is posted back to this chat once a shop is assigned.

_MIME_IMG = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}
MAX_REQUEST_PHOTOS = 10

REQ_PROMPT = (
    "🛠 <b>Request service</b>\n"
    "Describe the problem in one message — include the truck number if you can, e.g. "
    "<i>“truck 101, left steer losing air”</i>. Attach a photo if you have one.\n"
    "<i>Send /cancel to stop.</i>"
)


def _state_key(chat_id: int, sender_id: int | None) -> tuple[int, int]:
    return (chat_id, sender_id if sender_id is not None else 0)


def _photo_file_id(msg: dict) -> str | None:
    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        return photos[-1].get("file_id")  # the last size is the largest
    return None


def _match_unit(db: Session, owner_id, unit: str):
    """The single fleet truck whose unit equals what the driver typed (case-
    insensitive, leading '#'/'truck' stripped), within this carrier. None if no
    or ambiguous match."""
    import re
    u = re.sub(r"^(truck|unit|#)\s*", "", unit.strip(), flags=re.IGNORECASE).strip().lstrip("#")
    if not u:
        return None
    from app.models import Vehicle
    rows = db.execute(select(Vehicle).where(
        Vehicle.owner_user_id == owner_id,
        func.lower(Vehicle.unit_number) == u.lower())).scalars().all()
    return rows[0] if len(rows) == 1 else None


def _find_vehicle_in_text(db: Session, owner_id, text: str):
    """A fleet truck whose unit number appears as a token in the driver's free
    text. Returns the Vehicle only when exactly one fleet unit matches."""
    import re
    words = set(re.findall(r"[a-z0-9]+", text.lower()))
    if not words:
        return None
    from app.models import Vehicle
    rows = db.execute(select(Vehicle).where(Vehicle.owner_user_id == owner_id)).scalars().all()
    hits = [v for v in rows if v.unit_number and v.unit_number.lower() in words]
    return hits[0] if len(hits) == 1 else None


def _ask_drivable(client: TelegramClient, chat_id: int, unit: str | None) -> None:
    where = f" <b>#{html.escape(unit)}</b>" if unit else ""
    client.send_inline(
        chat_id, f"Can truck{where} move on its own?",
        [[{"text": "✅ Yes, it drives", "callback_data": "req:move:yes"},
          {"text": "🛑 No, it's down", "callback_data": "req:move:no"}]],
    )


def _start_request(db: Session, states: dict, chat_id: int, sender_id: int | None,
                   client: TelegramClient, initial_text: str = "") -> None:
    link = db.execute(
        select(TelegramLink).where(TelegramLink.chat_id == chat_id)).scalar_one_or_none()
    if link is None:
        client.send_message(chat_id, "This chat is not connected yet. Send <b>/start &lt;code&gt;</b> (ask dispatch for the code).")
        return
    states[_state_key(chat_id, sender_id)] = {
        "step": "description", "owner_id": link.owner_user_id,
        "description": "", "photo_ids": [], "vehicle_id": None,
        "truck_unit": None, "drivable": None, "location_text": None,
        "loc_lat": None, "loc_lng": None,
    }
    if initial_text.strip():
        _advance_request(db, states, chat_id, sender_id, client, text=initial_text)
    else:
        client.send_message(chat_id, REQ_PROMPT)


def _advance_request(db: Session, states: dict, chat_id: int, sender_id: int | None,
                     client: TelegramClient, *, text: str = "", photo_id: str | None = None,
                     location: tuple | None = None) -> None:
    key = _state_key(chat_id, sender_id)
    st = states.get(key)
    if st is None:
        return
    if photo_id and len(st["photo_ids"]) < MAX_REQUEST_PHOTOS:
        st["photo_ids"].append(photo_id)
    step = st["step"]

    if step == "description":
        desc = (text or "").strip()
        if not desc:
            client.send_message(chat_id, "Got it 👍 Now tell me in a few words what's wrong.")
            return
        st["description"] = desc[:4000]
        veh = _find_vehicle_in_text(db, st["owner_id"], desc)
        if veh is not None:
            st["vehicle_id"], st["truck_unit"] = str(veh.id), veh.unit_number
            st["step"] = "drivable"
            _ask_drivable(client, chat_id, veh.unit_number)
        else:
            st["step"] = "truck"
            client.send_message(chat_id, "Which truck is this? Send the <b>unit number</b>.")
        return

    if step == "truck":
        unit = (text or "").strip()
        veh = _match_unit(db, st["owner_id"], unit)
        if veh is None:
            client.send_message(
                chat_id,
                f"I couldn't find truck <b>{html.escape(unit)}</b> in your fleet. "
                "Check the number and send it again, or /cancel.")
            return
        st["vehicle_id"], st["truck_unit"] = str(veh.id), veh.unit_number
        st["step"] = "drivable"
        _ask_drivable(client, chat_id, veh.unit_number)
        return

    if step == "drivable":
        ans = (text or "").strip().lower()
        if ans in ("yes", "y", "yep", "it drives", "drives", "can", "moving"):
            st["drivable"] = True
        elif ans in ("no", "n", "nope", "down", "stuck", "dead", "can't", "cant"):
            st["drivable"] = False
        else:
            _ask_drivable(client, chat_id, st.get("truck_unit"))
            return
        st["step"] = "location"
        client.send_message(
            chat_id,
            "📍 Where is the truck now? Send an <b>address or city</b>, "
            "or tap 📎 → <b>Location</b> to share your spot.")
        return

    if step == "location":
        if location is not None:
            try:
                st["loc_lat"], st["loc_lng"] = float(location[0]), float(location[1])
            except (TypeError, ValueError):
                st["loc_lat"], st["loc_lng"] = None, None
            st["location_text"] = "Shared location"
        else:
            loc = (text or "").strip()
            if not loc:
                client.send_message(chat_id, "Send the truck's location (address or city), or share a pin.")
                return
            st["location_text"] = loc[:255]
        _finish_request(db, states, key, chat_id, client, st)


def _finish_request(db: Session, states: dict, key, chat_id: int,
                    client: TelegramClient, st: dict) -> None:
    from app.api.work_orders import create_work_order_row
    from app.models import User, WorkOrderPriority, WorkOrderServiceType
    from app.services import gemini

    owner_id = st["owner_id"]
    vehicle_id = uuid.UUID(st["vehicle_id"]) if st.get("vehicle_id") else None
    lat, lng = st.get("loc_lat"), st.get("loc_lng")
    loc_text = st.get("location_text")
    if lat is None and loc_text and loc_text != "Shared location":
        from app.services.geo import resolve_query
        res = resolve_query(db, loc_text)
        if res.get("mode") == "point":
            lat, lng = res["lat"], res["lng"]

    ai = gemini.analyze_description(st["description"]) if gemini.is_configured() else None

    drivable = st.get("drivable")
    if drivable is False:
        service_type = WorkOrderServiceType.TOWING
        priority = WorkOrderPriority.URGENT
    else:
        service_type = WorkOrderServiceType.REPAIR
        rec = (ai or {}).get("recommended_service_type")
        if rec:
            try:
                service_type = WorkOrderServiceType(rec)
            except ValueError:
                pass
        priority = (WorkOrderPriority.URGENT if (ai or {}).get("urgency") == "high"
                    else WorkOrderPriority.NORMAL)

    desc = st["description"]
    if drivable is not None:
        desc += f"\n\n[Driver via Telegram: truck {'can move' if drivable else 'cannot move'}]"

    actor = db.get(User, owner_id)
    wo = create_work_order_row(
        db, owner_user_id=owner_id, actor_id=actor.id if actor else None,
        vehicle_id=vehicle_id, service_type=service_type, priority=priority,
        description=desc, location_text=loc_text, location_lat=lat, location_lng=lng,
        ai_analysis=ai, tg_chat_id=chat_id,
    )
    db.flush()
    _save_request_photos(db, wo, st.get("photo_ids") or [], client, owner_id)
    db.commit()
    states.pop(key, None)

    unit = st.get("truck_unit") or "—"
    summary = (ai or {}).get("summary") or st["description"][:140]
    lines = [
        f"✅ <b>Work order WO-{wo.wo_number}</b> created for truck <b>#{html.escape(str(unit))}</b>.",
        html.escape(summary),
    ]
    tags = []
    if (ai or {}).get("urgency"):
        tags.append(f"Urgency: <b>{html.escape(ai['urgency'])}</b>")
    if drivable is False:
        tags.append("not drivable → <b>towing</b>")
    if tags:
        lines.append(" · ".join(tags))
    if get_settings().shop_call_enabled:
        lines.append("Tap below and I'll call nearby shops for instant price + ETA quotes.")
        client.send_inline(chat_id, "\n".join(lines), [[
            {"text": "🔎 Find shops (AI quotes)", "callback_data": f"wo:getquotes:{wo.id}"}]])
    else:
        lines.append("We're finding a shop — I'll post the shop name, address and phone here once it's booked.")
        client.send_message(chat_id, "\n".join(lines))


def _save_request_photos(db: Session, wo, file_ids: list[str],
                         client: TelegramClient, owner_id) -> None:
    """Download each photo the driver attached and store it as a work-order photo.
    Best-effort: a file that won't download or isn't a real image is skipped."""
    from app.api.tg import _image_ext
    from app.models import WorkOrderAttachment

    media = Path(get_settings().media_dir)
    for fid in file_ids[:MAX_REQUEST_PHOTOS]:
        f = client.get_file(fid)
        fp = (f or {}).get("file_path")
        if not fp:
            continue
        content = client.download_file(fp)
        ext = _image_ext(content[:16]) if content else None
        if ext is None:
            continue
        media.mkdir(parents=True, exist_ok=True)
        name = f"wo-{secrets.token_hex(16)}.{ext}"
        (media / name).write_bytes(content)
        db.add(WorkOrderAttachment(
            work_order_id=wo.id, kind="photo", filename=name,
            original_name=None, content_type=_MIME_IMG.get(ext), uploaded_by=owner_id))


def notify_tg_shop_assigned(chat_id, wo_number, shop_name, business_id=None) -> None:
    """Post the booked shop (name, address, phone) back to the chat the request
    came from. Opens its own client/session; best-effort — never raises (so it's
    safe to run from a background task after a shop is assigned)."""
    try:
        if not chat_id:
            return
        parts = [f"🔧 <b>Shop booked for WO-{wo_number}</b>"]
        if shop_name:
            parts.append(f"🏪 {html.escape(shop_name)}")
        if business_id is not None:
            from app.db import SessionLocal
            from app.models import Business
            with SessionLocal() as db:
                biz = db.get(Business, business_id)
                if biz is not None:
                    addr = ", ".join(x for x in [biz.address_raw, biz.city, biz.state] if x)
                    if addr:
                        parts.append(f"📍 {html.escape(addr)}")
                    if biz.phone:
                        parts.append(f"📞 {html.escape(biz.phone)}")
        make_client().send_message(int(chat_id), "\n".join(parts))
    except Exception:
        pass


def _authz_wo_chat(db: Session, wo, chat_id: int) -> bool:
    """A chat may act on a work order only if the order originated from that chat
    AND the chat is still linked to the order's carrier. A relink to a different
    carrier (or an unlinked chat) revokes access even if tg_chat_id still matches."""
    if wo is None or wo.tg_chat_id != chat_id:
        return False
    link = db.execute(
        select(TelegramLink).where(TelegramLink.chat_id == chat_id)
    ).scalar_one_or_none()
    return link is not None and link.owner_user_id == wo.owner_user_id


def _cb_get_quotes(db: Session, chat_id: int, wo_id_str: str,
                   client: TelegramClient) -> None:
    """Driver tapped "Find shops (AI quotes)": run the AI shop-calling for this
    work order and post the ranked shortlist (or the manual-call numbers) back to
    the chat via the live client. Gated by the feature flag; a stale button in a
    foreign chat is ignored."""
    if not get_settings().shop_call_enabled:
        return
    from app.models import WorkOrder, WorkOrderEvent, WorkOrderQuote, WorkOrderStatus
    from app.services.shop_calling.orchestrator import dispatch_quote_calls, run_quote_calls
    try:
        wo = db.get(WorkOrder, uuid.UUID(wo_id_str))
    except (ValueError, TypeError):
        return
    if not _authz_wo_chat(db, wo, chat_id):
        return
    # Mirror the web get-quotes gate: only open / looking_for_shop may dial, and
    # an OPEN order moves to looking_for_shop first (so the first quote can land
    # it on quote_received). Repeated taps are safe — the dispatch/inline paths
    # are idempotent (per-business dedupe / existing-call guard).
    if wo.status not in (WorkOrderStatus.OPEN, WorkOrderStatus.LOOKING_FOR_SHOP):
        return
    if wo.status == WorkOrderStatus.OPEN:
        db.add(WorkOrderEvent(
            work_order_id=wo.id, actor_id=None, from_status=wo.status.value,
            to_status=WorkOrderStatus.LOOKING_FOR_SHOP.value, note="Finding shops (AI quotes)"))
        wo.status = WorkOrderStatus.LOOKING_FOR_SHOP
        db.commit()
    # Real engine: dispatch async calls; quotes arrive later via the result
    # callback and are pushed here progressively. Post a "calling" note now.
    if get_settings().shop_call_engine == "ringcentral":
        callback_base = get_settings().public_api_base
        if not callback_base:  # fail closed — never dial without a trusted callback URL
            client.send_message(chat_id, "Shop-calling isn't fully set up yet. Try later.")
            return
        dispatch_quote_calls(db, wo.id, callback_base=callback_base)
        client.send_message(
            chat_id,
            f"📞 Calling shops for WO-{wo.wo_number} now — I'll post quotes here as they come in.")
        return
    summary = run_quote_calls(db, wo.id, notify=False)
    if summary.unresolved_location:
        client.send_message(chat_id,
                            "I couldn't pin the truck's location yet — share a pin or an address.")
        return
    quotes: list = []
    if not summary.no_quotes:
        quotes = list(db.execute(
            select(WorkOrderQuote).where(WorkOrderQuote.work_order_id == wo.id)
        ).scalars().all())
        quotes.sort(key=lambda q: (q.rank is None, q.rank or 0, q.created_at))
    notify_tg_quotes_ready(wo, quotes, summary.candidates_without_answer, client=client)


def _cb_accept_quote(db: Session, chat_id: int, quote_id_str: str,
                     client: TelegramClient) -> None:
    """Driver tapped a "Book" button: commit that quote (accept + decline others +
    approve) and confirm. The work order is derived from the quote, so the callback
    carries only the quote id (two UUIDs would exceed Telegram's 64-byte limit)."""
    if not get_settings().shop_call_enabled:
        return
    from app.api.work_orders import commit_driver_quote
    from app.models import WorkOrder, WorkOrderQuote, WorkOrderStatus
    try:
        quote = db.get(WorkOrderQuote, uuid.UUID(quote_id_str))
    except (ValueError, TypeError):
        return
    if quote is None:
        return
    wo = db.get(WorkOrder, quote.work_order_id)
    if not _authz_wo_chat(db, wo, chat_id):
        return
    if wo.status != WorkOrderStatus.QUOTE_RECEIVED:
        client.send_message(chat_id,
                            f"WO-{wo.wo_number} is already {wo.status.value.replace('_', ' ')}.")
        return
    commit_driver_quote(db, wo, quote, actor=None)
    db.commit()
    parts = [f"✅ <b>Booked for WO-{wo.wo_number}</b>"]
    if wo.shop_name:
        parts.append(f"🏪 {html.escape(wo.shop_name)}")
    if quote.price_cents is not None:
        parts.append(f"💲 ${quote.price_cents / 100:,.2f}")
    if quote.eta_minutes is not None:
        parts.append(f"⏱ ETA {quote.eta_minutes} min")
    elif quote.eta:
        parts.append(f"⏱ {html.escape(quote.eta)}")
    parts.append("Dispatch has been notified.")
    client.send_message(chat_id, "\n".join(parts))


def notify_tg_quotes_ready(wo, quotes: list, no_answer: list | None = None,
                           *, client: TelegramClient | None = None, db=None) -> None:
    """Post the AI shop-calling result to the driver's Telegram chat: a ranked
    shortlist with one "Book" button per quote, or — when no shop answered — the
    shops' phone numbers to call manually. Best-effort; never raises. Opens its own
    bot client when none is passed (the orchestrator's cross-surface push).

    Progressive shortlist (async path): when `db` is given, the quote message is
    sent once and its id persisted on `wo.tg_quotes_msg_id`, then EDITED in place
    as later quotes arrive. Phase-1 callers pass no `db` and get send-only."""
    try:
        chat_id = getattr(wo, "tg_chat_id", None)
        if not chat_id:
            return
        cl = client or make_client()
        if quotes:
            lines = [f"🔎 <b>Quotes for WO-{wo.wo_number}</b> — tap to book:"]
            rows = []
            for q in quotes:
                bits = []
                if q.price_cents is not None:
                    bits.append(f"${q.price_cents / 100:,.0f}")
                if q.eta_minutes is not None:
                    bits.append(f"ETA {q.eta_minutes} min")
                elif q.eta:
                    bits.append(str(q.eta))
                if q.distance_mi is not None:
                    bits.append(f"{q.distance_mi:g} mi")
                detail = (" — " + " · ".join(bits)) if bits else ""
                lines.append(f"• <b>{html.escape(q.shop_name or 'Shop')}</b>{html.escape(detail)}")
                rows.append([{"text": f"Book {(q.shop_name or 'shop')[:28]}",
                              "callback_data": f"wo:accept:{q.id}"}])
            text = "\n".join(lines)
            existing_mid = getattr(wo, "tg_quotes_msg_id", None)
            if db is not None and existing_mid:
                cl.edit_inline(int(chat_id), int(existing_mid), text, rows)
            else:
                mid = cl.send_inline(int(chat_id), text, rows)
                if db is not None and mid:
                    wo.tg_quotes_msg_id = mid
                    db.commit()
        else:
            lines = ["No shop picked up just yet. You can call these directly:"]
            for n in (no_answer or []):
                lines.append(f"• {html.escape(n['name'])} — {html.escape(n['phone'])}")
            lines.append("Dispatch has been notified too.")
            cl.send_message(int(chat_id), "\n".join(lines))
    except Exception:  # noqa: BLE001 - a notify hiccup must never fail the run
        pass


def make_inspection_link(db: Session, link: TelegramLink,
                         tg_user_id: int | None = None) -> str:
    """Mint a short-lived one-time token bound to this carrier + chat (and the
    Telegram user who ran /pti, so a video can be bound to the same person) and
    return the mini-app URL that carries it. Used for both group and private
    entry so the page can authorize without Telegram initData (groups have none)."""
    token = secrets.token_urlsafe(24)
    db.add(PtiToken(token=token, owner_user_id=link.owner_user_id, chat_id=link.chat_id,
                    tg_user_id=tg_user_id, driver_name=link.driver_name,
                    expires_at=utcnow() + TOKEN_TTL))
    db.commit()
    return f"{mini_app_url()}?t={token}"


def post_result(client: TelegramClient, chat_id: int, text: str, report_url: str | None) -> None:
    """Post the inspection result back to the chat it was launched from. Best
    effort — a send failure (bot removed, network) must not fail the submit."""
    try:
        if report_url:
            client.send_link_button(chat_id, text, "📋 Open report", report_url)
        else:
            client.send_message(chat_id, text)
    except httpx.HTTPError:
        pass


def mini_app_url() -> str:
    from app.config import get_settings
    return f"{get_settings().frontend_url.rstrip('/')}/tg/pti"


def make_client() -> TelegramClient:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set.")
    return TelegramClient(token)


def validate_init_data(init_data: str, max_age_seconds: int = 86400) -> dict | None:
    """Verify a Telegram Web App initData string and return the parsed user.

    The hash is HMAC-SHA256 of the sorted data-check-string, keyed by
    HMAC-SHA256("WebAppData", bot_token). Returns {"id", "name", "username",
    "auth_date"} when valid and fresh, else None.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token or not init_data:
        return None
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None
    received = pairs.pop("hash", None)
    if not received:
        return None
    check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received):
        return None
    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        auth_date = 0
    if max_age_seconds and auth_date and (time.time() - auth_date) > max_age_seconds:
        return None
    try:
        user = json.loads(pairs.get("user") or "null")
    except ValueError:
        user = None
    if not user or "id" not in user:
        return None
    name = " ".join(x for x in [user.get("first_name"), user.get("last_name")] if x).strip()
    return {"id": int(user["id"]), "name": name or "Driver",
            "username": user.get("username"), "auth_date": auth_date}

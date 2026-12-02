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
import os
import secrets
import time
import uuid
from datetime import timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import DriverLinkCode, PreTripInspection, PtiToken, TelegramLink, utcnow

API = "https://api.telegram.org"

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


HELP = ("👋 This is the YourFleet driver bot.\n\n"
        "• <b>/start &lt;code&gt;</b> — connect to your carrier (ask dispatch for the code)\n"
        "• <b>/pti</b> — open your pre-trip inspection")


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


def post_video_result(client: TelegramClient, pti: PreTripInspection) -> None:
    """Once the clip is attached, post the inspection result + report link to the
    chat — the same message a photo inspection posts, just deferred until now."""
    from app.api.tg import report_sig  # lazy: avoids import cycle
    base = get_settings().frontend_url.rstrip("/")
    url = f"{base}/tg/report?id={pti.id}&k={report_sig(pti.id)}"
    label = "Post-trip" if pti.inspection_type == "post" else "Pre-trip"
    outcome = "✅ All clear" if pti.result == "pass" else f"⚠️ {pti.defect_count} issue(s) flagged"
    who = f" · {html.escape(pti.driver_name)}" if pti.driver_name else ""
    where = f" — Unit #{html.escape(pti.unit_number)}" if pti.unit_number else ""
    text = f"{outcome}\n<b>{label} inspection done</b>{where}{who}"
    post_result(client, pti.chat_id, text, url)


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
    db.commit()
    post_video_result(client, pti)


def handle_update(db: Session, states: dict, update: dict, client: TelegramClient) -> None:
    """Handle one Telegram update: connect a driver, launch the Mini App, or
    receive a walk-around video for a video-mode inspection. The photo inspection
    runs in the web app, so there is no chat checklist. `states` is unused."""
    cb = update.get("callback_query")
    if cb:
        client.answer_callback(cb.get("id", ""))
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

    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2 and parts[1].strip():
            link = _link(db, chat_id, parts[1], tg_name, tg_username)
            if link is None:
                client.send_message(chat_id, "❌ That code is invalid or expired. Ask dispatch for a new one.")
            else:
                client.send_webapp_button(
                    chat_id, f"✅ Connected, {link.driver_name}! Tap below to start an inspection 👇",
                    "🔧 Start inspection", mini_app_url())
        else:
            client.send_message(chat_id, HELP)
        return

    # /pti works in a private chat and in a group. In a group, Telegram delivers
    # "/pti@yourfleet1_bot"; strip the @mention. Reply with a tokenized link
    # (opens in the in-app browser) — plus a WebApp button in private chats.
    cmd = text.split()[0].split("@", 1)[0] if text else ""
    if cmd == "/pti":
        link = db.execute(
            select(TelegramLink).where(TelegramLink.chat_id == chat_id)).scalar_one_or_none()
        if link is None:
            client.send_message(chat_id, "This chat is not connected yet. Send <b>/start &lt;code&gt;</b> (ask dispatch for the code).")
            return
        url = make_inspection_link(db, link, sender_id)
        is_private = (msg.get("chat") or {}).get("type") == "private"
        if is_private:
            client.send_webapp_button(chat_id, "Tap below to start your inspection 👇",
                                      "🔧 Start inspection", url)
        else:
            client.send_link_button(chat_id, "Tap below to start your inspection 👇",
                                    "🔧 Start inspection", url)
        return

    client.send_message(chat_id, HELP)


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

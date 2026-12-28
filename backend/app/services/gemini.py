"""Gemini vision: suggest possible defects from an inspection photo.

Optional — idle unless GEMINI_API_KEY is set. It only ever SUGGESTS; a human
(manager) confirms before a defect is recorded. Uses the Generative Language
REST API (generativelanguage.googleapis.com) so there's no SDK dependency.
"""
from __future__ import annotations

import base64
import json
import logging
import time

import httpx

from app.config import get_settings

ROOT = "https://generativelanguage.googleapis.com"
BASE = f"{ROOT}/v1beta"

_PROMPT = (
    "You are inspecting a commercial truck during a pre/post-trip inspection. "
    "This photo should show: {label}. Look for a clearly visible defect or "
    "safety issue (damage, leak, flat/low tire, cracked light or glass, missing "
    "or loose part, worn tread, etc.). Be conservative: only flag a problem that "
    "is clearly visible. Respond ONLY as JSON with keys: "
    '"seen" (a short phrase naming what the photo actually shows), '
    '"matches" (true/false: does the photo show the expected item?), '
    '"defect" (true/false), "severity" ("minor"|"major" or null), '
    '"description" (a short phrase about the defect, or empty string).'
)

log = logging.getLogger(__name__)


class GeminiUnavailable(Exception):
    """Gemini couldn't be used because of a service or config problem (see
    _check_status). Distinct from a None result: Gemini got the request, but the
    media or the answer is unusable."""


def _is_config_error(r: httpx.Response) -> bool:
    """Whether a 400 is about our key or project rather than what we sent."""
    try:
        error = r.json()["error"]
        return (error.get("status") in ("UNAUTHENTICATED", "PERMISSION_DENIED")
                or any(d.get("reason") == "API_KEY_INVALID"
                       for d in error.get("details") or [] if isinstance(d, dict))
                or "api key not valid" in str(error.get("message")).lower())
    except Exception:  # unreadable body: not a recognised config reason
        return False


def _check_status(r: httpx.Response) -> None:
    """Raise GeminiUnavailable for a service or config failure. Returns on a 200
    and on any other 4xx, which means Gemini refused the media or request."""
    code = r.status_code
    if code == 200:
        return
    if (400 <= code < 500 and code not in (401, 403, 404, 429)
            and not (code == 400 and _is_config_error(r))):
        return
    raise GeminiUnavailable(f"HTTP {code}")


def is_configured() -> bool:
    return bool(get_settings().gemini_api_key)


def analyze_photo(image_bytes: bytes, item_label: str, mime: str = "image/jpeg") -> dict | None:
    """Return {"defect": bool, "severity": str|None, "description": str,
    "seen": str, "matches": bool}, or None if the photo is empty or refused, or
    the answer is unusable. Raises GeminiUnavailable on a service or config problem.
    Failures are logged so they aren't invisible."""
    s = get_settings()
    if not s.gemini_api_key:
        raise GeminiUnavailable("not configured")
    if not image_bytes:
        return None
    body = {
        "contents": [{
            "parts": [
                {"text": _PROMPT.format(label=item_label)},
                {"inline_data": {"mime_type": mime,
                                 "data": base64.b64encode(image_bytes).decode("ascii")}},
            ],
        }],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    try:
        r = httpx.post(
            f"{BASE}/models/{s.gemini_model}:generateContent",
            params={"key": s.gemini_api_key}, json=body, timeout=30,
        )
        if r.status_code != 200:
            # Body carries Google's reason (bad key, quota, unknown model); never the key.
            log.warning("gemini %s for %r: %s", r.status_code, item_label, r.text[:300])
            _check_status(r)
            return None
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = next(p["text"] for p in parts if p.get("text") and not p.get("thought"))
        out = json.loads(text)
        if not isinstance(out, dict):
            raise ValueError("not a JSON object")
    except httpx.HTTPError as e:
        log.warning("gemini request failed for %r: %s", item_label, type(e).__name__)
        # `from None`: httpx errors embed the URL, which carries the API key.
        raise GeminiUnavailable(type(e).__name__) from None
    except (AttributeError, KeyError, IndexError, StopIteration, TypeError, ValueError) as e:
        log.warning("gemini gave an unusable answer for %r: %r", item_label, e)
        return None
    defect = bool(out.get("defect"))
    severity = out.get("severity")
    if severity not in ("minor", "major"):
        severity = "major" if defect else None
    return _normalize(out)


_TRIAGE_PROMPT = (
    "You are a fleet maintenance dispatcher triaging a commercial-truck repair "
    "request written by a driver or fleet manager. Read the free-text description "
    "and return a concise structured triage that a human dispatcher (and later an "
    "AI phone agent calling repair shops) can act on. Be practical and conservative: "
    "do not invent details the text does not support; leave a field null/empty when "
    "unknown.\n"
    "Description:\n\"\"\"\n{description}\n\"\"\"\n"
    "Respond ONLY as JSON with keys: "
    '"summary" (one plain-English sentence restating the problem), '
    '"system" (the main affected system, e.g. "Transmission", "Brakes", '
    '"Electrical", "Tires", "Engine", "Cooling", or null), '
    '"component" (the specific part if identifiable, else null), '
    '"likely_cause" (a short phrase, or null), '
    '"urgency" ("low" | "medium" | "high"), '
    '"recommended_service_type" (one of "repair", "pm", "inspection", "roadside", '
    '"towing", "parking", "truck_wash", "order_parts", or null; "pm" means '
    "scheduled/preventive maintenance), "
    '"questions_for_shop" (array of 2-4 short questions a dispatcher should ask the '
    "shop to get an accurate quote)."
)

_SERVICE_TYPES = {"repair", "pm", "inspection", "roadside", "towing",
                  "parking", "truck_wash", "order_parts"}
_URGENCY = {"low", "medium", "high"}


def analyze_description(description: str) -> dict | None:
    """Gemini's structured triage of a repair-request description. Returns a dict
    with keys summary/system/component/likely_cause/urgency/
    recommended_service_type/questions_for_shop, or None if Gemini isn't
    configured or the call fails. Never raises."""
    s = get_settings()
    text_in = (description or "").strip()
    if not s.gemini_api_key or len(text_in) < 3:
        return None
    body = {
        "contents": [{"parts": [{"text": _TRIAGE_PROMPT.format(description=text_in[:4000])}]}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    try:
        r = httpx.post(
            f"{BASE}/models/{s.gemini_model}:generateContent",
            params={"key": s.gemini_api_key}, json=body, timeout=30,
        )
        if r.status_code != 200:
            log.warning("gemini triage %s: %s", r.status_code, r.text[:300])
            return None
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = next(p["text"] for p in parts if p.get("text") and not p.get("thought"))
        out = json.loads(text)
        if not isinstance(out, dict):
            raise ValueError("not a JSON object")
    except httpx.HTTPError as e:
        log.warning("gemini triage request failed: %s", type(e).__name__)
        return None
    except (KeyError, IndexError, StopIteration, TypeError, ValueError) as e:
        log.warning("gemini triage gave an unusable answer: %r", e)
        return None
    return normalize_triage(out)


def normalize_triage(out: dict) -> dict:
    """Coerce a triage object into our stable, bounded shape. Used both on the
    Gemini response and when storing a client-submitted analysis."""
    def _str(v: object, n: int) -> str | None:
        v = str(v).strip() if v not in (None, "") else ""
        return v[:n] or None

    urgency = out.get("urgency")
    urgency = urgency if urgency in _URGENCY else "medium"
    svc = out.get("recommended_service_type")
    svc = svc if svc in _SERVICE_TYPES else None
    questions = out.get("questions_for_shop")
    if not isinstance(questions, list):
        questions = []
    questions = [str(q).strip()[:200] for q in questions if str(q).strip()][:4]
    return {
        "summary": _str(out.get("summary"), 400),
        "system": _str(out.get("system"), 60),
        "component": _str(out.get("component"), 80),
        "likely_cause": _str(out.get("likely_cause"), 200),
        "urgency": urgency,
        "recommended_service_type": svc,
        "questions_for_shop": questions,
    }


def _normalize(out: dict) -> dict:
    """Coerce one Gemini finding into our stable shape."""
    defect = bool(out.get("defect"))
    severity = out.get("severity")
    if severity not in ("minor", "major"):
        severity = "major" if defect else None
    return {
        "defect": defect,
        "severity": severity,
        "description": str(out.get("description") or "")[:300],
        "seen": str(out.get("seen") or "")[:120],
        "matches": out.get("matches") is True,  # unconfirmed unless said so
    }


_VIDEO_PROMPT = (
    "You are a fleet mechanic reviewing a driver's walk-around inspection VIDEO of a "
    "commercial truck (tractor and, if present, a trailer). The driver pans across the "
    "vehicle. For EACH part listed below, say what the video actually shows for it and "
    "whether there is a CLEARLY visible defect or safety issue (leak, flat / low / badly "
    "worn tire, body or frame damage, cracked light or glass, missing or loose part, etc.). "
    "Be conservative: only flag a problem that is clearly visible in the video. If a part "
    "never appears, set matches=false and defect=false.\n"
    "Parts to check (use these exact keys):\n{items}\n"
    'Respond ONLY as JSON: {{"items": [{{"key": <one of the keys above>, '
    '"seen": <short phrase of what the video shows for this part>, '
    '"matches": <true if the video clearly shows this part>, '
    '"defect": <true or false>, "severity": <"minor"|"major" or null>, '
    '"description": <short phrase about the defect, or empty string>}}]}}'
)


def _upload_video(data: bytes, mime: str) -> str | None:
    """Upload a video to the Gemini File API (resumable) and return its file_uri
    once it is ACTIVE, or None if processing FAILED, timed out, or a 200 reply is
    unusable, or Gemini refuses the upload. Raises GeminiUnavailable on a service
    or config problem.

    Videos exceed the 20 MB inline-request cap, so they must go through the File
    API before generateContent can reference them."""
    s = get_settings()
    try:
        start = httpx.post(
            f"{ROOT}/upload/v1beta/files", params={"key": s.gemini_api_key},
            headers={
                "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(len(data)),
                "X-Goog-Upload-Header-Content-Type": mime, "Content-Type": "application/json",
            },
            json={"file": {"display_name": "pti-walkaround"}}, timeout=30)
        up = start.headers.get("x-goog-upload-url")
        if start.status_code != 200 or not up:
            log.warning("gemini file upload start failed: %s %s", start.status_code, start.text[:200])
            _check_status(start)
            return None  # refused, or a 200 without an upload URL
        fin = httpx.post(up, headers={
            "Content-Length": str(len(data)), "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize"}, content=data, timeout=180)
        if fin.status_code != 200:
            log.warning("gemini file upload finalize failed: %s %s", fin.status_code, fin.text[:200])
            _check_status(fin)
            return None
        f = fin.json().get("file") or {}
        name, uri, state = f.get("name"), f.get("uri"), f.get("state")
        # Processing is async; poll until the file is ACTIVE before referencing it.
        for _ in range(40):
            if state == "ACTIVE":
                return uri
            if state == "FAILED":
                log.warning("gemini file processing FAILED for %s", name)
                return None
            time.sleep(3)
            g = httpx.get(f"{BASE}/{name}", params={"key": s.gemini_api_key}, timeout=20)
            if g.status_code != 200:
                log.warning("gemini file poll failed: %s %s", g.status_code, g.text[:200])
                _check_status(g)
                return None
            fj = g.json()
            fj = fj.get("file", fj)  # GET may return the resource bare or wrapped
            state, uri = fj.get("state", state), fj.get("uri", uri)
        return uri if state == "ACTIVE" else None
    except httpx.HTTPError as e:
        log.warning("gemini file upload error: %s", type(e).__name__)
        raise GeminiUnavailable(type(e).__name__) from None
    except (AttributeError, KeyError, ValueError, TypeError) as e:
        log.warning("gemini file upload unusable response: %r", e)
        return None


def analyze_video(video_bytes: bytes, items: list[dict], mime: str = "video/mp4") -> dict | None:
    """Review a walk-around inspection video against the checklist. Returns a dict
    keyed by item key -> normalized finding ({defect, severity, description, seen,
    matches}), or None if the clip is empty, refused or unprocessable, or the
    answer is unusable. Raises GeminiUnavailable on a service or config problem."""
    s = get_settings()
    if not s.gemini_api_key:
        raise GeminiUnavailable("not configured")
    if not video_bytes:
        return None
    file_uri = _upload_video(video_bytes, mime)
    if not file_uri:
        return None
    items_txt = "\n".join(f"- {it['key']}: {it['label']}" for it in items)
    body = {
        "contents": [{"parts": [
            {"text": _VIDEO_PROMPT.format(items=items_txt)},
            {"file_data": {"mime_type": mime, "file_uri": file_uri}},
        ]}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    try:
        r = httpx.post(
            f"{BASE}/models/{s.gemini_model}:generateContent",
            params={"key": s.gemini_api_key}, json=body, timeout=120)
        if r.status_code != 200:
            log.warning("gemini video %s: %s", r.status_code, r.text[:300])
            _check_status(r)
            return None
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = next(p["text"] for p in parts if p.get("text") and not p.get("thought"))
        out = json.loads(text)
        rows = out.get("items") if isinstance(out, dict) else out
        if not isinstance(rows, list):
            raise ValueError("no items array")
        valid = {it["key"] for it in items}
        result: dict = {}
        for row in rows:
            if isinstance(row, dict) and row.get("key") in valid:
                result[row["key"]] = _normalize(row)
    except httpx.HTTPError as e:
        log.warning("gemini video request failed: %s", type(e).__name__)
        raise GeminiUnavailable(type(e).__name__) from None
    except (AttributeError, KeyError, IndexError, StopIteration, TypeError, ValueError) as e:
        log.warning("gemini video gave an unusable answer: %r", e)
        return None
    return result or None

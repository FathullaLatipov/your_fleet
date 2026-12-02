"""Gemini vision: suggest possible defects from an inspection photo.

Optional — idle unless GEMINI_API_KEY is set. It only ever SUGGESTS; a human
(manager) confirms before a defect is recorded. Uses the Generative Language
REST API (generativelanguage.googleapis.com) so there's no SDK dependency.
"""
from __future__ import annotations

import base64
import json
import logging

import httpx

from app.config import get_settings

BASE = "https://generativelanguage.googleapis.com/v1beta"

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


def is_configured() -> bool:
    return bool(get_settings().gemini_api_key)


def analyze_photo(image_bytes: bytes, item_label: str, mime: str = "image/jpeg") -> dict | None:
    """Return {"defect": bool, "severity": str|None, "description": str,
    "seen": str, "matches": bool} or None if Gemini isn't configured or the
    call fails. Never raises; failures are logged so they aren't invisible."""
    s = get_settings()
    if not s.gemini_api_key or not image_bytes:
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
            return None
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = next(p["text"] for p in parts if p.get("text") and not p.get("thought"))
        out = json.loads(text)
        if not isinstance(out, dict):
            raise ValueError("not a JSON object")
    except httpx.HTTPError as e:
        log.warning("gemini request failed for %r: %s", item_label, type(e).__name__)
        return None
    except (KeyError, IndexError, StopIteration, TypeError, ValueError) as e:
        log.warning("gemini gave an unusable answer for %r: %r", item_label, e)
        return None
    defect = bool(out.get("defect"))
    severity = out.get("severity")
    if severity not in ("minor", "major"):
        severity = "major" if defect else None
    return {
        "defect": defect,
        "severity": severity,
        "description": str(out.get("description") or "")[:300],
        "seen": str(out.get("seen") or "")[:120],
        "matches": out.get("matches") is not False,
    }

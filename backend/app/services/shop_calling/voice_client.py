"""HTTP client to the Node RingCentral voice-service (Phase 2).

`dispatch_call` POSTs one call job and returns immediately — the voice-service
enqueues it, calls the shop over the next few minutes, and POSTs the result back
to `callback_url`. Secrets (the shared bearer token) come from settings and are
never put in a log line or an exception message; neither is the shop's phone.
"""
from __future__ import annotations

import httpx


class VoiceDispatchError(RuntimeError):
    """The voice-service could not accept a call job."""


def dispatch_call(*, call_id: str, phone: str, context: dict,
                  callback_url: str, settings, record: bool = True,
                  lang: str = "en", timeout: float = 10.0,
                  sip: dict | None = None) -> None:
    """POST a single call job to the voice-service. Raises VoiceDispatchError on
    any transport/HTTP failure (the caller marks that call FAILED and moves on).

    `sip` = the carrier's own RingCentral line (domain, outbound_proxy, username,
    password, authorization_id); omitted → the voice edge's default line."""
    base = (getattr(settings, "voice_service_url", "") or "").rstrip("/")
    if not base:
        raise VoiceDispatchError("voice_service_url is not configured")
    payload = {
        "call_id": call_id, "phone_e164": phone, "context": context,
        "callback_url": callback_url, "record": record, "lang": lang,
    }
    if sip:
        payload["sip"] = sip
    headers = {"Authorization": f"Bearer {settings.voice_service_token}"}
    try:
        r = httpx.post(f"{base}/calls", json=payload, headers=headers, timeout=timeout)
        r.raise_for_status()
    except httpx.HTTPError as e:  # message is type-only — never leak url/phone/token
        raise VoiceDispatchError(
            f"voice-service dispatch failed: {type(e).__name__}") from e

"""Twilio (or SignalWire's Twilio-compatible API): place outbound calls, answer with a
Media Stream, verify webhooks."""

import base64
import hashlib
import hmac
from xml.sax.saxutils import escape, quoteattr

import httpx

from voice_service.config import Settings

API = "https://api.twilio.com/2010-04-01"


def stream_twiml(stream_url: str, params: dict[str, str]) -> str:
    """TwiML that connects the call audio to our WebSocket in both directions."""
    param_xml = "".join(
        f"<Parameter name={quoteattr(k)} value={quoteattr(v)}/>" for k, v in params.items()
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Connect><Stream url={quoteattr(stream_url)}>{param_xml}</Stream>"
        "</Connect></Response>"
    )


def say_and_hangup_twiml(text: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Say>{escape(text)}</Say><Hangup/></Response>"
    )


def compute_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    """Twilio's X-Twilio-Signature: HMAC-SHA1 of the URL plus sorted POST params."""
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def request_signature(headers) -> str:
    """Twilio sends X-Twilio-Signature; SignalWire X-SignalWire-Signature (same algorithm)."""
    return headers.get("X-SignalWire-Signature") or headers.get("X-Twilio-Signature", "")


def signature_is_valid(auth_token: str, url: str, params: dict[str, str], signature: str) -> bool:
    return hmac.compare_digest(compute_signature(auth_token, url, params), signature or "")


class TwilioClient:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._client = client or httpx.AsyncClient(
            base_url=f"{settings.telephony_api}/Accounts/{settings.twilio_account_sid}",
            auth=(settings.twilio_account_sid or "", settings.twilio_auth_token or ""),
            timeout=httpx.Timeout(15.0, connect=5.0),
        )

    async def create_call(self, to: str, answer_url: str, recording_callback: str) -> str:
        resp = await self._client.post(
            "/Calls.json",
            data={
                "To": to,
                "From": self._settings.twilio_from_number,
                "Url": answer_url,
                "Record": "true",
                "RecordingStatusCallback": recording_callback,
                "MachineDetection": "Enable",
            },
        )
        resp.raise_for_status()
        return resp.json()["sid"]

    async def create_test_call(
        self,
        to: str,
        answer_url: str,
        time_limit_s: int,
        status_callback: str | None = None,
        recording_callback: str | None = None,
    ) -> str:
        """Phone test: no recording, no answering-machine detection, hard time limit."""
        data = {
            "To": to,
            "From": self._settings.twilio_from_number,
            "Url": answer_url,
            "TimeLimit": str(time_limit_s),
        }
        if status_callback:  # ringing / answered / completed, busy, no-answer, failed
            data["StatusCallback"] = status_callback
            data["StatusCallbackEvent"] = ["initiated", "ringing", "answered", "completed"]
        if recording_callback:  # both sides, one per channel; Twilio stores the file
            data["Record"] = "true"
            data["RecordingChannels"] = "dual"
            data["RecordingStatusCallback"] = recording_callback
            data["RecordingStatusCallbackEvent"] = "completed"
        resp = await self._client.post("/Calls.json", data=data)
        resp.raise_for_status()
        return resp.json()["sid"]

    async def recording_mp3(self, recording_sid: str) -> bytes:
        resp = await self._client.get(f"/Recordings/{recording_sid}.mp3")
        resp.raise_for_status()
        return resp.content

    async def hang_up(self, call_sid: str) -> None:
        resp = await self._client.post(f"/Calls/{call_sid}.json", data={"Status": "completed"})
        resp.raise_for_status()

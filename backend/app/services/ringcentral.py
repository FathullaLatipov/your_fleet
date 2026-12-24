"""Sign in with RingCentral: a carrier's own line for AI shop calling.

A carrier connects their OWN RingCentral from Profile → Integrations. We run the
OAuth auth-code flow once, find the signed-in user's Existing Phone device
(API type ``OtherPhone`` — the only kind the voice edge's SIP SDK can use; an
admin without one gets the company's only Existing Phone, whichever user holds it), read
its SIP credentials, store them encrypted on the carrier's ``Integration`` row
(provider ``ringcentral``) and discard the OAuth token. Every real shop call for
that carrier then carries those credentials to the voice-service, so the call
goes out from the carrier's own number.

Secrets (SIP password, OAuth tokens, client secret) never go into a log line, an
exception message or an API response; RingCentral response bodies are never
echoed — errors are mapped to short user-facing messages.
"""
from __future__ import annotations

import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Integration, utcnow
from app.services import crypto

PROVIDER = "ringcentral"
STATE_PURPOSE = "rc-oauth"
STATE_TTL = timedelta(minutes=10)
CALLBACK_PATH = "/integrations/ringcentral/callback"
_TIMEOUT = 15.0

MSG_REJECTED = "RingCentral sign-in expired or was rejected. Please connect again."
MSG_UNREACHABLE = "Couldn't reach RingCentral. Please try again in a minute."
MSG_NO_DEVICE = (
    "No Existing Phone device on your RingCentral user. In the RingCentral Admin Portal "
    "add one (Phone System → Phones & Devices → Add Device → Other Phones → Existing "
    "Phone), then connect again.")
MSG_FORBIDDEN = (
    "RingCentral didn't allow reading your phone's SIP settings. Sign in as a RingCentral "
    "admin and try again.")
MSG_BAD_SIP = "RingCentral returned incomplete SIP settings for your Existing Phone device."
MSG_MANY_DEVICES = (
    "Your RingCentral company has several Existing Phone devices. Sign in to RingCentral as "
    "the user whose Existing Phone should make the calls.")
MSG_COMPANY_TOO_BIG = (
    "Your RingCentral company has too many users to search. Sign in to RingCentral as "
    "the user whose Existing Phone should make the calls.")
# An admin without their own Existing Phone: how many company users we look through.
MAX_COMPANY_USERS = 200


class RingCentralError(Exception):
    """A user-facing failure message. Never carries secrets or RingCentral bodies."""


@dataclass(frozen=True)
class SipLine:
    domain: str
    outbound_proxy: str
    username: str
    password: str
    authorization_id: str
    device_id: str
    device_name: str | None
    phone_number: str | None

    def __repr__(self) -> str:  # never print the password
        return f"SipLine(device_id={self.device_id!r}, username=…{self.username[-4:]})"

    def creds(self) -> dict:
        """The five values the voice edge's SIP softphone needs."""
        return {"domain": self.domain, "outbound_proxy": self.outbound_proxy,
                "username": self.username, "password": self.password,
                "authorization_id": self.authorization_id}


# ---------------------------------------------------------------- config

def is_configured(settings) -> bool:
    return bool(settings.ringcentral_client_id and settings.ringcentral_client_secret)


def server_url(settings) -> str:
    return (settings.ringcentral_server_url or "https://platform.ringcentral.com").rstrip("/")


def redirect_uri(settings) -> str:
    return settings.ringcentral_redirect_uri or (
        settings.frontend_url.rstrip("/") + CALLBACK_PATH)


# ---------------------------------------------------------------- OAuth state (CSRF)

def _state_key(settings) -> str:
    return settings.jwt_secret + ":" + STATE_PURPOSE


def make_state(settings, user_id: uuid.UUID) -> str:
    payload = {"sub": str(user_id), "purpose": STATE_PURPOSE,
               "nonce": secrets.token_urlsafe(12), "exp": utcnow() + STATE_TTL}
    return jwt.encode(payload, _state_key(settings), algorithm="HS256")


def verify_state(settings, state: str, user_id: uuid.UUID) -> bool:
    """True only for an unexpired state we signed for THIS user."""
    try:
        payload = jwt.decode(state, _state_key(settings), algorithms=["HS256"])
    except jwt.PyJWTError:
        return False
    return payload.get("purpose") == STATE_PURPOSE and payload.get("sub") == str(user_id)


def authorize_url(settings, state: str) -> str:
    q = urlencode({"response_type": "code", "client_id": settings.ringcentral_client_id,
                   "redirect_uri": redirect_uri(settings), "state": state})
    return f"{server_url(settings)}/restapi/oauth/authorize?{q}"


# ---------------------------------------------------------------- SIP info helpers

def normalize_domain(domain: str) -> str:
    """The SIP SDK wants the domain without a port (sip.ringcentral.com, not …:5060)."""
    return (domain or "").strip().split(":", 1)[0]


def pick_proxy(proxies: list[dict] | None) -> str:
    """Regional TLS proxy with its port: NA proxyTLS, else any proxyTLS, else any proxy."""
    proxies = [p for p in (proxies or []) if isinstance(p, dict)]
    for p in proxies:
        if p.get("region") == "NA" and p.get("proxyTLS"):
            return p["proxyTLS"]
    for p in proxies:
        if p.get("proxyTLS"):
            return p["proxyTLS"]
    for p in proxies:
        if p.get("proxy"):
            return p["proxy"]
    raise RingCentralError(MSG_BAD_SIP)


def pick_device(records: list[dict] | None) -> dict | None:
    for d in records or []:
        if isinstance(d, dict) and d.get("type") == "OtherPhone" and d.get("id"):
            return d
    return None


def _device_phone(device: dict) -> str | None:
    for line in device.get("phoneLines") or []:
        num = ((line or {}).get("phoneInfo") or {}).get("phoneNumber")
        if num:
            return str(num)
    return None


# ---------------------------------------------------------------- RingCentral calls

def _json(r: httpx.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _basic(settings) -> httpx.BasicAuth:
    return httpx.BasicAuth(settings.ringcentral_client_id, settings.ringcentral_client_secret)


def _exchange_code(http: httpx.Client, settings, code: str) -> str:
    r = http.post(f"{server_url(settings)}/restapi/oauth/token", auth=_basic(settings),
                  headers={"Accept": "application/json"},
                  data={"grant_type": "authorization_code", "code": code,
                        "redirect_uri": redirect_uri(settings)})
    if r.status_code != 200:
        raise RingCentralError(MSG_REJECTED)
    token = _json(r).get("access_token")
    if not token:
        raise RingCentralError(MSG_REJECTED)
    return token


def _get(http: httpx.Client, settings, token: str, path: str) -> httpx.Response:
    return http.get(f"{server_url(settings)}{path}",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})


def _revoke(http: httpx.Client, settings, token: str) -> None:
    try:
        http.post(f"{server_url(settings)}/restapi/oauth/revoke", auth=_basic(settings),
                  data={"token": token})
    except httpx.HTTPError:
        pass  # best effort: the token expires on its own


def _has_more_pages(data: dict) -> bool:
    nav = data.get("navigation") if isinstance(data.get("navigation"), dict) else {}
    paging = data.get("paging") if isinstance(data.get("paging"), dict) else {}
    try:
        total_pages = int(paging.get("totalPages") or 1)
    except (TypeError, ValueError):
        total_pages = 1
    return bool(nav.get("nextPage")) or total_pages > 1


def _company_other_phones(http: httpx.Client, settings, token: str) -> list[dict]:
    """Existing Phones of every user in the signed-in user's company (read only).

    Only an admin may list other users' devices; for anyone else RingCentral answers
    401/403 and we return [] so the caller shows the usual "no Existing Phone" message.
    The caller connects a device only when it is the company's ONLY one, so the search
    must be complete: a partial user or device list fails closed instead of guessing."""
    r = _get(http, settings, token, "/restapi/v1.0/account/~/extension?type=User&perPage=1000")
    if r.status_code in (401, 403):
        return []
    if r.status_code != 200:
        raise RingCentralError(MSG_UNREACHABLE)
    data = _json(r)
    users = [e for e in (data.get("records") or []) if isinstance(e, dict) and e.get("id")]
    if _has_more_pages(data) or len(users) > MAX_COMPANY_USERS:
        raise RingCentralError(MSG_COMPANY_TOO_BIG)
    found: dict[str, dict] = {}
    for ext in users:
        r = _get(http, settings, token,
                 f"/restapi/v1.0/account/~/extension/{ext['id']}/device?perPage=100")
        if r.status_code in (401, 403):
            return []
        if r.status_code != 200:  # incl. 429: we can't see every device, so don't pick one
            raise RingCentralError(MSG_UNREACHABLE)
        devices = _json(r)
        if _has_more_pages(devices):
            raise RingCentralError(MSG_COMPANY_TOO_BIG)
        for d in devices.get("records") or []:
            if isinstance(d, dict) and d.get("type") == "OtherPhone" and d.get("id"):
                found.setdefault(str(d["id"]), d)
    return list(found.values())


def _find_device(http: httpx.Client, settings, token: str) -> dict:
    """The signed-in user's own Existing Phone; failing that (an admin whose company's
    Existing Phone sits on another user), the company's only Existing Phone."""
    r = _get(http, settings, token, "/restapi/v1.0/account/~/extension/~/device?perPage=100")
    if r.status_code in (401, 403):
        raise RingCentralError(MSG_FORBIDDEN)
    if r.status_code != 200:
        raise RingCentralError(MSG_UNREACHABLE)
    data = _json(r)
    device = pick_device(data.get("records") or data.get("devices"))
    if device is not None:
        return device
    company = _company_other_phones(http, settings, token)
    if not company:
        raise RingCentralError(MSG_NO_DEVICE)
    if len(company) > 1:
        raise RingCentralError(MSG_MANY_DEVICES)
    return company[0]


def _read_line(http: httpx.Client, settings, token: str) -> SipLine:
    device = _find_device(http, settings, token)

    r = _get(http, settings, token, f"/restapi/v1.0/account/~/device/{device['id']}/sip-info")
    if r.status_code in (401, 403):
        raise RingCentralError(MSG_FORBIDDEN)
    if r.status_code != 200:
        raise RingCentralError(MSG_UNREACHABLE)
    info = _json(r)
    fields = {k: str(info.get(k) or "").strip()
              for k in ("domain", "userName", "password", "authorizationId")}
    if not all(fields.values()):
        raise RingCentralError(MSG_BAD_SIP)
    return SipLine(
        domain=normalize_domain(fields["domain"]),
        outbound_proxy=pick_proxy(info.get("outboundProxies")),
        username=fields["userName"], password=fields["password"],
        authorization_id=fields["authorizationId"], device_id=str(device["id"]),
        device_name=(str(device.get("name") or "").strip()[:64] or None),
        phone_number=_device_phone(device))


def fetch_sip_line(settings, code: str, http: httpx.Client | None = None) -> SipLine:
    """Exchange the auth code, read the user's Existing Phone SIP credentials, then
    revoke the access token (we keep only the SIP credentials)."""
    own = http is None
    http = http or httpx.Client(timeout=_TIMEOUT)
    try:
        try:
            token = _exchange_code(http, settings, code)
        except httpx.HTTPError as e:
            raise RingCentralError(MSG_UNREACHABLE) from e
        try:
            return _read_line(http, settings, token)
        except httpx.HTTPError as e:
            raise RingCentralError(MSG_UNREACHABLE) from e
        finally:
            _revoke(http, settings, token)
    finally:
        if own:
            http.close()


# ---------------------------------------------------------------- storage

def line_row(db: Session, owner_id: uuid.UUID) -> Integration | None:
    return db.execute(
        select(Integration).where(Integration.owner_user_id == owner_id,
                                  Integration.provider == PROVIDER)
        .order_by(Integration.created_at)
    ).scalars().first()


def save_line(db: Session, owner_id: uuid.UUID, line: SipLine) -> Integration:
    """Upsert the carrier's single RingCentral line row. Caller commits."""
    row = line_row(db, owner_id)
    if row is None:
        row = Integration(owner_user_id=owner_id, provider=PROVIDER)
        db.add(row)
    now = utcnow()
    digits = "".join(ch for ch in (line.phone_number or line.username) if ch.isdigit())
    row.token_encrypted = crypto.encrypt(json.dumps({**line.creds(), "device_id": line.device_id}))
    row.token_last4 = digits[-4:] or None
    row.label = line.device_name
    row.status = "connected"
    row.last_error = None
    row.last_checked_at = now
    row.connected_at = now
    return row


def line_creds_for_owner(db: Session, owner_id: uuid.UUID) -> dict | None:
    """The carrier's SIP creds for a real call, or None when not connected/readable."""
    row = line_row(db, owner_id)
    if row is None or row.status != "connected":
        return None
    raw = crypto.decrypt(row.token_encrypted)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    keys = ("domain", "outbound_proxy", "username", "password", "authorization_id")
    creds = {k: data.get(k) for k in keys}
    return creds if all(isinstance(v, str) and v for v in creds.values()) else None

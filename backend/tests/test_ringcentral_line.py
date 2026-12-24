"""Per-carrier RingCentral line for AI shop calling ("Sign in with RingCentral").

The OAuth code is exchanged once, the user's Existing Phone (OtherPhone) device is
found, its SIP credentials are stored encrypted on the carrier's Integration row,
and every real shop call for that carrier carries them to the voice-service."""
import base64
import json
import urllib.parse
from datetime import timedelta

import httpx
import jwt
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import Integration, utcnow
from app.services import crypto
from app.services import ringcentral as rc
from tests.test_api import client, login, make_user  # noqa: F401
from tests.test_fleet import fleet_user

_SIP_INFO = {
    "domain": "sip.ringcentral.com:5060",
    "outboundProxies": [
        {"region": "EMEA", "proxy": "sip40.ringcentral.com:5090", "proxyTLS": "sip40.ringcentral.com:5096"},
        {"region": "NA", "proxy": "sip20.ringcentral.com:5090", "proxyTLS": "sip20.ringcentral.com:5096"},
    ],
    "userName": "13475550226",
    "password": "S1P-SECRET-pw",
    "authorizationId": "802512345678",
}
_DEVICES = {"records": [
    {"id": "111", "type": "SoftPhone", "name": "RingCentral App"},
    {"id": "222", "type": "OtherPhone", "name": "AI line",
     "phoneLines": [{"phoneInfo": {"phoneNumber": "+13475550226"}}]},
]}


def _configure(monkeypatch, **over):
    s = get_settings()
    vals = {"ringcentral_client_id": "cid-123", "ringcentral_client_secret": "csecret-xyz",
            "ringcentral_server_url": "https://platform.example.test",
            "ringcentral_redirect_uri": "", "frontend_url": "https://app.example.test", **over}
    for k, v in vals.items():
        monkeypatch.setattr(s, k, v)
    return s


class _FakeRC:
    """httpx.MockTransport handler that plays RingCentral."""

    def __init__(self, devices=None, sip_status=200, token_status=200, devices_status=200,
                 company=None, company_extra=None, ext_status=None):
        self.devices = _DEVICES if devices is None else devices
        self.sip_status = sip_status
        self.token_status = token_status
        self.devices_status = devices_status
        # {extension_id: [device, ...]} for an admin's company; None = not an admin
        # (listing the company's users is refused with 403).
        self.company = company
        self.company_extra = company_extra or {}  # e.g. paging/navigation of the user list
        self.ext_status = ext_status or {}  # {extension_id: HTTP status of its device list}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/restapi/oauth/token":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "AT-1", "token_type": "bearer",
                                             "expires_in": 3600, "refresh_token": "RT-1"})
        if path == "/restapi/oauth/revoke":
            return httpx.Response(200)
        if path == "/restapi/v1.0/account/~/extension/~/device":
            if self.devices_status != 200:
                return httpx.Response(self.devices_status, json={"errorCode": "CMN-401"})
            return httpx.Response(200, json=self.devices)
        if path == "/restapi/v1.0/account/~/extension":
            if self.company is None:
                return httpx.Response(403, json={"errorCode": "CMN-408"})
            assert request.url.params.get("type") == "User"
            return httpx.Response(200, json={"records": [
                {"id": ext_id, "type": "User"} for ext_id in self.company], **self.company_extra})
        if path.startswith("/restapi/v1.0/account/~/extension/") and path.endswith("/device"):
            ext_id = path.split("/")[-2]
            if ext_id in self.ext_status:
                return httpx.Response(self.ext_status[ext_id], json={"errorCode": "CMN-500"})
            if self.company is None or ext_id not in self.company:
                return httpx.Response(404)
            return httpx.Response(200, json={"records": self.company[ext_id]})
        if path == "/restapi/v1.0/account/~/device/222/sip-info":
            if self.sip_status != 200:
                return httpx.Response(self.sip_status, json={"errorCode": "CMN-401"})
            return httpx.Response(200, json=_SIP_INFO)
        return httpx.Response(404)


def _client(fake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake))


# ---------------------------------------------------------------- pure helpers

def test_normalize_domain_strips_port():
    assert rc.normalize_domain("sip.ringcentral.com:5060") == "sip.ringcentral.com"
    assert rc.normalize_domain(" sip.ringcentral.com ") == "sip.ringcentral.com"


def test_pick_proxy_prefers_na_tls_then_any_tls_then_plain():
    assert rc.pick_proxy(_SIP_INFO["outboundProxies"]) == "sip20.ringcentral.com:5096"
    assert rc.pick_proxy([{"region": "APAC", "proxy": "a:5090", "proxyTLS": "a:5096"}]) == "a:5096"
    assert rc.pick_proxy([{"region": "NA", "proxy": "b:5090"}]) == "b:5090"
    with pytest.raises(rc.RingCentralError):
        rc.pick_proxy([])


def test_pick_device_takes_first_other_phone():
    assert rc.pick_device(_DEVICES["records"])["id"] == "222"
    assert rc.pick_device([{"id": "1", "type": "SoftPhone"}]) is None


def test_redirect_uri_defaults_to_frontend_callback(monkeypatch):
    s = _configure(monkeypatch)
    assert rc.redirect_uri(s) == "https://app.example.test/integrations/ringcentral/callback"
    s = _configure(monkeypatch, ringcentral_redirect_uri="https://x.test/cb")
    assert rc.redirect_uri(s) == "https://x.test/cb"


# ---------------------------------------------------------------- state (CSRF)

def test_state_round_trip_and_binds_user(monkeypatch):
    import uuid
    s = _configure(monkeypatch)
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    st = rc.make_state(s, u1)
    assert rc.verify_state(s, st, u1) is True
    assert rc.verify_state(s, st, u2) is False
    assert rc.verify_state(s, st + "x", u1) is False
    assert rc.verify_state(s, "garbage", u1) is False


def test_state_expires(monkeypatch):
    import uuid
    s = _configure(monkeypatch)
    uid = uuid.uuid4()
    expired = jwt.encode({"sub": str(uid), "purpose": "rc-oauth", "nonce": "n",
                          "exp": utcnow() - timedelta(minutes=1)},
                         s.jwt_secret + ":rc-oauth", algorithm="HS256")
    assert rc.verify_state(s, expired, uid) is False
    # a regular login token (different key/purpose) is not a valid state
    other = jwt.encode({"sub": str(uid), "exp": utcnow() + timedelta(minutes=5)},
                       s.jwt_secret, algorithm="HS256")
    assert rc.verify_state(s, other, uid) is False


def test_authorize_url_carries_client_redirect_and_state(monkeypatch):
    s = _configure(monkeypatch)
    url = rc.authorize_url(s, "STATE123")
    parsed = urllib.parse.urlparse(url)
    q = dict(urllib.parse.parse_qsl(parsed.query))
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == \
        "https://platform.example.test/restapi/oauth/authorize"
    assert q == {"response_type": "code", "client_id": "cid-123", "state": "STATE123",
                 "redirect_uri": "https://app.example.test/integrations/ringcentral/callback"}


# ---------------------------------------------------------------- fetch_sip_line

def test_fetch_sip_line_exchanges_code_and_reads_other_phone(monkeypatch):
    s = _configure(monkeypatch)
    fake = _FakeRC()
    line = rc.fetch_sip_line(s, "CODE-1", http=_client(fake))
    assert line.domain == "sip.ringcentral.com"
    assert line.outbound_proxy == "sip20.ringcentral.com:5096"
    assert line.username == "13475550226" and line.password == "S1P-SECRET-pw"
    assert line.authorization_id == "802512345678"
    assert line.device_id == "222" and line.device_name == "AI line"
    assert line.phone_number == "+13475550226"

    tok = fake.requests[0]
    assert tok.url.path == "/restapi/oauth/token"
    assert tok.headers["authorization"] == "Basic " + base64.b64encode(b"cid-123:csecret-xyz").decode()
    form = dict(urllib.parse.parse_qsl(tok.content.decode()))
    assert form == {"grant_type": "authorization_code", "code": "CODE-1",
                    "redirect_uri": "https://app.example.test/integrations/ringcentral/callback"}
    api_calls = [r for r in fake.requests if r.url.path.startswith("/restapi/v1.0")]
    assert all(r.headers["authorization"] == "Bearer AT-1" for r in api_calls)
    # the user's own Existing Phone wins: the company is never looked through
    assert "/restapi/v1.0/account/~/extension" not in [r.url.path for r in fake.requests]
    # the access token is thrown away (revoked) once the SIP creds are read
    assert fake.requests[-1].url.path == "/restapi/oauth/revoke"


def test_admin_without_own_phone_gets_the_company_existing_phone(monkeypatch):
    """Midwest Runner case: the admin signs in, the Existing Phone is on another user."""
    s = _configure(monkeypatch)
    fake = _FakeRC(devices={"records": [{"id": "111", "type": "SoftPhone"}]}, company={
        "100": [{"id": "111", "type": "SoftPhone"}],
        "44": [{"id": "222", "type": "OtherPhone", "name": "Accounting Department Existing Phone",
                "phoneLines": [{"phoneInfo": {"phoneNumber": "+16085149596"}}]}],
    })
    line = rc.fetch_sip_line(s, "CODE", http=_client(fake))
    assert line.device_id == "222"
    assert line.device_name == "Accounting Department Existing Phone"
    assert line.phone_number == "+16085149596"
    assert line.username == "13475550226" and line.authorization_id == "802512345678"
    # read only: every RingCentral API call is a GET
    assert all(r.method == "GET" for r in fake.requests if r.url.path.startswith("/restapi/v1.0"))
    assert fake.requests[-1].url.path == "/restapi/oauth/revoke"


def test_admin_with_several_company_phones_must_pick_by_signing_in(monkeypatch):
    s = _configure(monkeypatch)
    fake = _FakeRC(devices={"records": []}, company={
        "44": [{"id": "222", "type": "OtherPhone"}],
        "45": [{"id": "333", "type": "OtherPhone"}],
    })
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(fake))
    assert "several Existing Phone" in str(e.value)
    assert fake.requests[-1].url.path == "/restapi/oauth/revoke"


_ONE_PHONE_COMPANY = {
    "100": [{"id": "111", "type": "SoftPhone"}],
    "44": [{"id": "222", "type": "OtherPhone"}],
}


def test_admin_search_fails_closed_when_user_list_has_more_pages(monkeypatch):
    """A partial user list could hide a second Existing Phone: don't pick one."""
    s = _configure(monkeypatch)
    fake = _FakeRC(devices={"records": []}, company=_ONE_PHONE_COMPANY,
                   company_extra={"navigation": {"nextPage": {"uri": "https://x/page2"}},
                                  "paging": {"page": 1, "totalPages": 2}})
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(fake))
    assert "too many users" in str(e.value)
    assert not any(r.url.path.endswith("/sip-info") for r in fake.requests)


def test_admin_search_fails_closed_over_the_user_cap(monkeypatch):
    s = _configure(monkeypatch)
    monkeypatch.setattr(rc, "MAX_COMPANY_USERS", 1)
    fake = _FakeRC(devices={"records": []}, company=_ONE_PHONE_COMPANY)
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(fake))
    assert "too many users" in str(e.value)
    assert not any(r.url.path.endswith("/sip-info") for r in fake.requests)


@pytest.mark.parametrize("status_code", [404, 429, 500])
def test_admin_search_fails_closed_when_a_user_device_list_fails(monkeypatch, status_code):
    s = _configure(monkeypatch)
    fake = _FakeRC(devices={"records": []}, company=_ONE_PHONE_COMPANY,
                   ext_status={"100": status_code})
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(fake))
    assert "reach RingCentral" in str(e.value)
    assert not any(r.url.path.endswith("/sip-info") for r in fake.requests)


def test_admin_company_without_existing_phone_explains(monkeypatch):
    s = _configure(monkeypatch)
    fake = _FakeRC(devices={"records": []}, company={"100": [{"id": "111", "type": "SoftPhone"}]})
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(fake))
    assert "Existing Phone" in str(e.value) and "several" not in str(e.value)


def test_fetch_sip_line_without_existing_phone_explains(monkeypatch):
    """A non-admin without their own Existing Phone (company listing refused)."""
    s = _configure(monkeypatch)
    fake = _FakeRC(devices={"records": [{"id": "111", "type": "SoftPhone"}]})
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(fake))
    assert "Existing Phone" in str(e.value)
    assert fake.requests[-1].url.path == "/restapi/oauth/revoke"


def test_fetch_sip_line_forbidden_sip_info_asks_for_admin(monkeypatch):
    s = _configure(monkeypatch)
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(_FakeRC(sip_status=403)))
    assert "admin" in str(e.value).lower()


def test_fetch_sip_line_rejected_code_is_short_message(monkeypatch):
    s = _configure(monkeypatch)
    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=_client(_FakeRC(token_status=400)))
    msg = str(e.value)
    assert "again" in msg.lower() and "invalid_grant" not in msg


def test_fetch_sip_line_network_error_is_user_message(monkeypatch):
    s = _configure(monkeypatch)

    def boom(request):
        raise httpx.ConnectError("down")

    with pytest.raises(rc.RingCentralError) as e:
        rc.fetch_sip_line(s, "CODE", http=httpx.Client(transport=httpx.MockTransport(boom)))
    assert "reach RingCentral" in str(e.value)


# ---------------------------------------------------------------- API

_LINE = rc.SipLine(domain="sip.ringcentral.com", outbound_proxy="sip20.ringcentral.com:5096",
                   username="13475550226", password="S1P-SECRET-pw",
                   authorization_id="802512345678", device_id="222",
                   device_name="AI line", phone_number="+13475550226")


class TestRingCentralLineApi:
    def test_line_not_configured(self, client, db, monkeypatch):
        _configure(monkeypatch, ringcentral_client_id="", ringcentral_client_secret="")
        _, h = fleet_user(client, db, "rc0@example.com")
        body = client.get("/api/integrations/ringcentral/line", headers=h).json()
        assert body["configured"] is False and body["status"] == "disconnected"
        r = client.post("/api/integrations/ringcentral/oauth/start", headers=h)
        assert r.status_code == 503

    def test_start_returns_authorize_url_with_state_for_this_user(self, client, db, monkeypatch):
        s = _configure(monkeypatch)
        u, h = fleet_user(client, db, "rc1@example.com")
        r = client.post("/api/integrations/ringcentral/oauth/start", headers=h)
        assert r.status_code == 200
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(r.json()["authorize_url"]).query))
        assert q["client_id"] == "cid-123"
        assert rc.verify_state(s, q["state"], u.id)

    def test_callback_stores_encrypted_line_and_hides_secrets(self, client, db, monkeypatch):
        s = _configure(monkeypatch)
        u, h = fleet_user(client, db, "rc2@example.com")
        seen = {}

        def fake_fetch(settings, code, http=None):
            seen["code"] = code
            return _LINE

        monkeypatch.setattr(rc, "fetch_sip_line", fake_fetch)
        r = client.post("/api/integrations/ringcentral/oauth/callback", headers=h,
                        json={"code": "CODE-9", "state": rc.make_state(s, u.id)})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body == {**body, "configured": True, "status": "connected",
                        "device_name": "AI line", "phone_last4": "0226", "last_error": None}
        assert "S1P-SECRET" not in r.text and "802512345678" not in r.text
        assert seen["code"] == "CODE-9"

        row = db.execute(select(Integration).where(
            Integration.owner_user_id == u.id, Integration.provider == "ringcentral")).scalar_one()
        assert "S1P-SECRET" not in (row.token_encrypted or "")
        stored = json.loads(crypto.decrypt(row.token_encrypted))
        assert stored["password"] == "S1P-SECRET-pw" and stored["device_id"] == "222"

        got = client.get("/api/integrations/ringcentral/line", headers=h).json()
        assert got["status"] == "connected" and got["phone_last4"] == "0226"
        assert rc.line_creds_for_owner(db, u.id) == {
            "domain": "sip.ringcentral.com", "outbound_proxy": "sip20.ringcentral.com:5096",
            "username": "13475550226", "password": "S1P-SECRET-pw",
            "authorization_id": "802512345678"}

    def test_reconnect_updates_the_same_row(self, client, db, monkeypatch):
        s = _configure(monkeypatch)
        u, h = fleet_user(client, db, "rc3@example.com")
        monkeypatch.setattr(rc, "fetch_sip_line", lambda settings, code, http=None: _LINE)
        for _ in range(2):
            assert client.post("/api/integrations/ringcentral/oauth/callback", headers=h,
                               json={"code": "C", "state": rc.make_state(s, u.id)}).status_code == 200
        rows = db.execute(select(Integration).where(
            Integration.owner_user_id == u.id, Integration.provider == "ringcentral")).scalars().all()
        assert len(rows) == 1

    def test_callback_rejects_state_of_another_user(self, client, db, monkeypatch):
        s = _configure(monkeypatch)
        other, _ = fleet_user(client, db, "rc4a@example.com")
        _, h = fleet_user(client, db, "rc4b@example.com")
        called = []
        monkeypatch.setattr(rc, "fetch_sip_line", lambda *a, **k: called.append(1) or _LINE)
        r = client.post("/api/integrations/ringcentral/oauth/callback", headers=h,
                        json={"code": "C", "state": rc.make_state(s, other.id)})
        assert r.status_code == 400 and called == []

    def test_callback_failure_returns_message_and_keeps_existing_line(self, client, db, monkeypatch):
        s = _configure(monkeypatch)
        u, h = fleet_user(client, db, "rc5@example.com")
        monkeypatch.setattr(rc, "fetch_sip_line", lambda settings, code, http=None: _LINE)
        client.post("/api/integrations/ringcentral/oauth/callback", headers=h,
                    json={"code": "C", "state": rc.make_state(s, u.id)})

        def fail(settings, code, http=None):
            raise rc.RingCentralError("No Existing Phone device on your RingCentral user.")

        monkeypatch.setattr(rc, "fetch_sip_line", fail)
        r = client.post("/api/integrations/ringcentral/oauth/callback", headers=h,
                        json={"code": "C2", "state": rc.make_state(s, u.id)})
        assert r.status_code == 400 and "Existing Phone" in r.json()["detail"]
        assert client.get("/api/integrations/ringcentral/line",
                          headers=h).json()["status"] == "connected"

    def test_disconnect_removes_line(self, client, db, monkeypatch):
        s = _configure(monkeypatch)
        u, h = fleet_user(client, db, "rc6@example.com")
        monkeypatch.setattr(rc, "fetch_sip_line", lambda settings, code, http=None: _LINE)
        client.post("/api/integrations/ringcentral/oauth/callback", headers=h,
                    json={"code": "C", "state": rc.make_state(s, u.id)})
        assert client.delete("/api/integrations/ringcentral/line", headers=h).status_code == 204
        assert client.get("/api/integrations/ringcentral/line",
                          headers=h).json()["status"] == "disconnected"
        assert rc.line_creds_for_owner(db, u.id) is None

    def test_generic_token_put_still_rejected(self, client, db, monkeypatch):
        _configure(monkeypatch)
        _, h = fleet_user(client, db, "rc7@example.com")
        r = client.put("/api/integrations/ringcentral", headers=h, json={"token": "raw-token-123"})
        assert r.status_code == 400

    def test_requires_auth(self, client, db, monkeypatch):
        _configure(monkeypatch)
        assert client.get("/api/integrations/ringcentral/line").status_code in (401, 403)
        assert client.post("/api/integrations/ringcentral/oauth/start").status_code in (401, 403)


# ---------------------------------------------------------------- voice client payload

def test_dispatch_call_adds_sip_only_when_given(monkeypatch):
    from app.services.shop_calling import voice_client
    sent = []

    class _Resp:
        def raise_for_status(self):
            return None

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return _Resp()

    monkeypatch.setattr(voice_client.httpx, "post", fake_post)

    class _S:
        voice_service_url = "http://voice:8080"
        voice_service_token = "t"

    kw = dict(call_id="c1", phone="+12145550001", context={}, callback_url="http://cb", settings=_S())
    voice_client.dispatch_call(**kw)
    voice_client.dispatch_call(**kw, sip={"domain": "d", "outbound_proxy": "p:5096",
                                          "username": "u", "password": "pw",
                                          "authorization_id": "a"})
    assert "sip" not in sent[0]
    assert sent[1]["sip"]["password"] == "pw"


def test_dispatch_call_error_never_mentions_sip(monkeypatch):
    from app.services.shop_calling import voice_client

    def boom(*a, **k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(voice_client.httpx, "post", boom)

    class _S:
        voice_service_url = "http://voice:8080"
        voice_service_token = "t"

    with pytest.raises(voice_client.VoiceDispatchError) as e:
        voice_client.dispatch_call(call_id="c1", phone="+12145550001", context={},
                                   callback_url="http://cb", settings=_S(),
                                   sip={"password": "S1P-SECRET-pw"})
    assert "S1P" not in str(e.value)

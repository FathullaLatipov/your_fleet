import pytest
from fastapi.testclient import TestClient

from voice_service import callback, edge_client
from voice_service.app import create_app
from voice_service.config import Settings
from voice_service.jobs import process_next

TOKEN = "test-token"
BODY = {
    "call_id": "call-1",
    "phone_e164": "+15550100",
    "context": {"part": "brake pad"},
    "callback_url": "http://backend.test/result",
    "record": False,
    "lang": "en",
}


@pytest.fixture
def app():
    s = Settings(_env_file=None, voice_service_token=TOKEN, edge_dial_url="http://edge.test/dial")
    return create_app(s, start_worker=False)


def test_requires_bearer(app):
    client = TestClient(app)
    assert client.post("/calls", json=BODY).status_code == 401
    r = client.post("/calls", json=BODY, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401


def test_accepts_and_stores_job(app):
    client = TestClient(app)
    r = client.post("/calls", json=BODY, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 202
    job = app.state.store.jobs["call-1"]
    assert job.phone == "+15550100"
    assert job.callback_url == BODY["callback_url"]


async def test_dial_error_posts_one_failed_result(app, monkeypatch):
    TestClient(app).post("/calls", json=BODY, headers={"Authorization": f"Bearer {TOKEN}"})
    sent = []

    async def bad_dial(url, token, call_id, phone, *, sip=None):
        raise RuntimeError("edge down")

    async def fake_post(url, token, body):
        sent.append((url, token, body))

    monkeypatch.setattr(edge_client, "dial", bad_dial)
    monkeypatch.setattr(callback, "post_result", fake_post)

    await process_next(app.state.store, app.state.settings)

    assert len(sent) == 1
    url, token, body = sent[0]
    assert url == BODY["callback_url"] and token == TOKEN
    assert body["outcome"] == "failed" and "status" not in body
    assert "call-1" not in app.state.store.jobs


# ---- per-carrier RingCentral line: the optional `sip` block ---------------------------

SIP = {
    "domain": "sip.ringcentral.com",
    "outbound_proxy": "sip10.ringcentral.com:5096",
    "username": "16505550123",
    "password": "pw-SECRET-9f8e7d",
    "authorization_id": "802398123",
}
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_job_without_sip_has_none(app):
    TestClient(app).post("/calls", json=BODY, headers=AUTH)
    assert app.state.store.jobs["call-1"].sip is None


def test_accepts_sip_and_keeps_it_out_of_repr(app):
    r = TestClient(app).post("/calls", json={**BODY, "sip": SIP}, headers=AUTH)
    assert r.status_code == 202
    assert SIP["password"] not in r.text
    job = app.state.store.jobs["call-1"]
    assert job.sip == SIP
    for value in SIP.values():
        assert value not in repr(job)


def test_call_in_repr_hides_sip():
    from voice_service.app import CallIn

    body = CallIn(**{**BODY, "sip": SIP})
    for value in (SIP["password"], SIP["username"], SIP["authorization_id"]):
        assert value not in repr(body) and value not in str(body)


@pytest.mark.parametrize(
    "bad",
    [
        {**SIP, "password": "x" * 257},
        {**SIP, "username": "u" * 65},
        {**SIP, "domain": ""},
        {k: v for k, v in SIP.items() if k != "authorization_id"},
        {**SIP, "password": 12345},
    ],
)
def test_rejects_bad_sip_without_echoing_it(app, bad):
    r = TestClient(app).post("/calls", json={**BODY, "sip": bad}, headers=AUTH)
    assert r.status_code == 422
    for value in bad.values():
        if len(str(value)) >= 5:  # skip "" (in every string) and other trivially short values
            assert str(value) not in r.text
    assert "call-1" not in app.state.store.jobs


async def test_process_next_passes_sip_to_the_edge(app, monkeypatch):
    TestClient(app).post("/calls", json={**BODY, "sip": SIP}, headers=AUTH)
    store = app.state.store
    store.done["call-1"].set()  # the session already finalized: do not block
    seen = []

    async def fake_dial(url, token, call_id, phone, *, sip=None):
        seen.append((call_id, phone, sip))

    monkeypatch.setattr(edge_client, "dial", fake_dial)
    await process_next(store, app.state.settings)
    assert seen == [("call-1", "+15550100", SIP)]


async def test_process_next_passes_no_sip_when_absent(app, monkeypatch):
    TestClient(app).post("/calls", json=BODY, headers=AUTH)
    app.state.store.done["call-1"].set()
    seen = []

    async def fake_dial(url, token, call_id, phone, *, sip=None):
        seen.append(sip)

    monkeypatch.setattr(edge_client, "dial", fake_dial)
    await process_next(app.state.store, app.state.settings)
    assert seen == [None]


async def test_dial_failure_with_sip_never_logs_it(app, monkeypatch, caplog):
    TestClient(app).post("/calls", json={**BODY, "sip": SIP}, headers=AUTH)
    sent = []

    async def bad_dial(url, token, call_id, phone, *, sip=None):
        raise RuntimeError(f"edge said no to {sip}")  # worst case: secret in the message

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(edge_client, "dial", bad_dial)
    monkeypatch.setattr(callback, "post_result", fake_post)
    with caplog.at_level("DEBUG"):
        await process_next(app.state.store, app.state.settings)
    assert sent and sent[0]["outcome"] == "failed"
    assert "dial failed call_id=call-1" in caplog.text
    for value in SIP.values():
        assert value not in caplog.text

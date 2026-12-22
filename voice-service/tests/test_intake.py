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

    async def bad_dial(url, call_id, phone):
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

"""WS /stream session: authorization, once-guarded finalize -> result callback, and the
sequential worker-await. Driven by the Fake harness from tests.harness (no Twilio, no paid API)."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import voice_service.jobs as jobs
import voice_service.phone_live as phone_live
from tests.harness import FakeStream, FakeTTS, VoicemailStream, media, until
from voice_service import callback, edge_client
from voice_service.app import create_app
from voice_service.brain import Action
from voice_service.config import Settings
from voice_service.jobs import Job, JobStore, process_next
from voice_service.phone_live import PhoneCall, silence_ulaw
from voice_service.speech.azure_stream import Final


class ShopStream(FakeStream):
    """A clean English caller final after 1 s of audio (the shop answers in English)."""

    def push(self, pcm):
        before, self.pushed = self.pushed, self.pushed + len(pcm)
        if before < 32000 <= self.pushed:
            self.on_final(Final("Yes, we can take a look at that brake job.", 0.1, 0.9))

TOKEN = "stream-token"
CALLBACK_URL = "http://backend.test/api/internal/shop-calls/call-1/result"
CONTEXT = {
    "carrier_name": "Acme Logistics",
    "service_type": "brake repair",
    "description": "front brakes grinding",
    "ai_analysis": "likely worn pads",
    "questions": ["Do you have the pads in stock?"],
}


def make_settings() -> Settings:
    return Settings(
        _env_file=None,
        voice_service_token=TOKEN,
        edge_dial_url="http://edge.test/dial",
        anthropic_api_key=None,
    )


def add_job(store: JobStore, call_id: str = "call-1") -> None:
    store.add(
        Job(
            call_id=call_id,
            phone="+15550100",
            context=dict(CONTEXT),
            callback_url=CALLBACK_URL,
            record=False,
            lang="en",
        )
    )


@pytest.fixture(autouse=True)
def _quiet_call_log(tmp_path, monkeypatch):
    monkeypatch.setattr(phone_live, "CALL_LOG", tmp_path / "calls.jsonl")
    FakeStream.instances, FakeTTS.texts = [], []


class QuoteBrain:
    """Shop answers once with an itemized quote and a 'quoted' outcome."""

    def start(self, line: str) -> None:
        pass

    async def reply(self, text, on_sentence=None, on_first_text=None):
        if on_first_text:
            on_first_text()
        line = "Thanks, noted."
        if on_sentence:
            await on_sentence(line)
        actions = [
            # Production shape: the record_quote tool nests the itemized quote under
            # "breakdown" (see SHOP_TOOLS); build_result must unwrap it.
            Action(
                "record_quote",
                {
                    "breakdown": {
                        "total_cents": 45000,
                        "eta_minutes": 120,
                        "earliest_service": "tomorrow 9am",
                    }
                },
            ),
            Action("set_outcome", {"outcome": "quoted", "note": "pads in stock"}),
        ]
        return SimpleNamespace(
            text=line, actions=actions, usage=None, ends_call=False, wants_human=False
        )


def app_with(settings, brain=None, stt=FakeStream):
    def factory(cs, send, **kw):
        kw.pop("brain", None)
        hang_up = kw.pop("hang_up", None)
        return PhoneCall(cs, send, hang_up, stt_factory=stt, tts_factory=FakeTTS, brain=brain, **kw)

    return create_app(settings, start_worker=False, call_factory=factory)


def start_event():
    return {
        "event": "start",
        "start": {"streamSid": "MZ1", "callSid": "CA1", "customParameters": {}},
    }


def connect(client: TestClient, call_id: str = "call-1"):
    """A /stream connection authenticated the only supported way: the bearer header."""
    return client.websocket_connect(
        f"/stream?call_id={call_id}", headers={"Authorization": f"Bearer {TOKEN}"}
    )


def test_unknown_call_id_closes_1008_and_never_calls_back(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    client = TestClient(app_with(make_settings(), brain=QuoteBrain()))
    with pytest.raises(WebSocketDisconnect) as exc:
        with connect(client, call_id="ghost") as ws:
            ws.send_text(json.dumps(start_event()))
            ws.receive_text()
    assert exc.value.code == 1008
    assert sent == []


def test_missing_token_closes_1008_without_a_session(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain())
    add_job(app.state.store)
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/stream?call_id=call-1") as ws:  # no token
            ws.receive_text()
    assert exc.value.code == 1008
    assert sent == []
    assert not app.state.store.done["call-1"].is_set()  # worker Event untouched


def test_wrong_token_closes_1008_without_a_session(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain())
    add_job(app.state.store)
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(
            "/stream?call_id=call-1", headers={"Authorization": "Bearer not-the-token"}
        ) as ws:
            ws.receive_text()
    assert exc.value.code == 1008
    assert sent == []
    assert not app.state.store.done["call-1"].is_set()


def test_token_via_query_param_is_rejected(monkeypatch):
    # The query string lands in access logs, so the master token must never ride there.
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain())
    add_job(app.state.store)
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/stream?call_id=call-1&token={TOKEN}") as ws:
            ws.send_text(json.dumps(start_event()))
            ws.receive_text()
    assert exc.value.code == 1008
    assert sent == []
    assert not app.state.store.done["call-1"].is_set()


def test_token_via_authorization_bearer_header_is_accepted(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain())
    add_job(app.state.store)
    client = TestClient(app)
    # No ?token=; the shared secret rides on the Authorization header instead.
    with client.websocket_connect(
        "/stream?call_id=call-1", headers={"Authorization": f"Bearer {TOKEN}"}
    ) as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "stop"}))
    assert len(sent) == 1


def test_store_claim_and_finalize_are_single_shot():
    store = JobStore()
    add_job(store)
    assert store.claim("call-1") is True
    assert store.claim("call-1") is False  # a second concurrent session is refused
    assert store.claim("ghost") is False  # unknown job
    assert store.mark_finalized("call-1") is True
    assert store.mark_finalized("call-1") is False  # finalize runs exactly once


def test_second_concurrent_stream_for_same_call_is_rejected_and_result_posts_once(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain(), stt=ShopStream)
    add_job(app.state.store)
    client = TestClient(app)
    with connect(client) as ws1:
        ws1.send_text(json.dumps(start_event()))
        until(ws1, "mark")  # session A claimed the job and greeted
        with pytest.raises(WebSocketDisconnect) as exc:
            with connect(client) as ws2:  # same call_id, concurrent
                ws2.send_text(json.dumps(start_event()))
                ws2.receive_text()
        assert exc.value.code == 1008
        ws1.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws1.send_text(json.dumps(media(silence_ulaw(1.0))))
        until(ws1, "mark")
        ws1.send_text(json.dumps({"event": "stop"}))
    assert len(sent) == 1  # only the claiming session finalized


def test_bare_connect_without_start_does_not_finalize_or_finish(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain())
    store = app.state.store
    add_job(store)
    client = TestClient(app)
    with connect(client):  # connect, never send start
        pass
    assert sent == []
    assert not store.done["call-1"].is_set()  # a non-claimed job never releases the worker
    assert "call-1" not in store.claimed


def test_quoted_call_posts_exactly_one_result_with_breakdown(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append((url, token, body))

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain(), stt=ShopStream)
    add_job(app.state.store)
    client = TestClient(app)
    with connect(client) as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")  # greeting -> turn-0
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))  # a caller final -> a reply
        until(ws, "mark")  # turn-1
        ws.send_text(json.dumps({"event": "stop"}))

    assert "Acme Logistics" in FakeTTS.texts[0]  # greeting = opening_line(carrier), spoken first
    assert "recorded" in FakeTTS.texts[0].lower()
    assert len(sent) == 1
    url, token, body = sent[0]
    assert url == CALLBACK_URL and token == TOKEN
    assert body["outcome"] == "quoted"
    assert body["breakdown"]["total_cents"] == 45000
    assert body["total_cents"] == 45000
    assert body["eta_text"] == "tomorrow 9am"


def test_disconnect_mid_call_posts_exactly_one_terminal_result(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain())
    add_job(app.state.store)
    client = TestClient(app)
    with connect(client) as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")  # greeting out; then drop the socket without a stop frame
    assert len(sent) == 1


def test_voicemail_is_reported_as_no_answer(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain(), stt=VoicemailStream)
    add_job(app.state.store)
    client = TestClient(app)
    with connect(client) as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # the machine speaks
        ws.send_text(json.dumps({"event": "stop"}))
    assert len(sent) == 1
    assert sent[0]["outcome"] == "no_answer"
    assert "breakdown" not in sent[0] and "total_cents" not in sent[0]


def test_the_agent_hangs_up_a_voicemail_by_closing_the_stream(monkeypatch):
    # Saturday 2026-12-26: two calls reached a voicemail and the agent "ended" them, but
    # the session had no way to hang up: the line stayed up until the edge's 10-minute
    # timer, and a dial meanwhile got 409 (that call never came). Closing the stream is
    # how the edge is told to drop the call (edge/src/bridge.ts).
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    seen = {}

    def factory(cs, send, **kw):
        kw.pop("brain", None)
        seen["hang_up"] = hang_up = kw.pop("hang_up", None)
        return PhoneCall(
            cs, send, hang_up, stt_factory=VoicemailStream, tts_factory=FakeTTS,
            brain=QuoteBrain(), **kw,
        )

    app = create_app(make_settings(), start_worker=False, call_factory=factory)
    add_job(app.state.store)
    client = TestClient(app)
    with connect(client) as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        assert callable(seen.get("hang_up"))  # the session can end the call at all
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(0.5))))  # the machine speaks
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                ws.receive_text()
        assert closed.value.code == 1000
    assert len(sent) == 1
    assert sent[0]["outcome"] == "no_answer"


def test_context_without_carrier_name_still_runs_and_posts_one_result(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)
    app = app_with(make_settings(), brain=QuoteBrain())
    store = app.state.store
    add_job(store)
    store.jobs["call-1"].context.pop("carrier_name")
    client = TestClient(app)
    with connect(client) as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "stop"}))
    assert "the carrier" in FakeTTS.texts[0]
    assert len(sent) == 1
    assert store.done["call-1"].is_set()


def test_build_shop_brain_tolerates_empty_context():
    from voice_service.profiles.shop_quote import build_shop_brain

    build_shop_brain(make_settings(), {})  # must not raise


def test_session_construction_failure_posts_one_failed_result_and_releases_worker(monkeypatch):
    sent = []

    async def fake_post(url, token, body):
        sent.append(body)

    monkeypatch.setattr(callback, "post_result", fake_post)

    def boom(*a, **kw):
        raise RuntimeError("brain init exploded")

    monkeypatch.setattr("voice_service.app.build_shop_brain", boom)
    app = app_with(make_settings(), brain=QuoteBrain())
    store = app.state.store
    add_job(store)
    client = TestClient(app)
    with connect(client) as ws:
        ws.send_text(json.dumps(start_event()))
        try:
            ws.receive_text()
        except Exception:
            pass
    assert len(sent) == 1
    assert sent[0]["outcome"] == "failed"
    assert store.done["call-1"].is_set()


async def test_worker_blocks_until_the_session_finalizes(monkeypatch):
    store = JobStore()
    add_job(store)
    dialed = []

    async def fake_dial(url, token, call_id, phone, *, sip=None):
        dialed.append(call_id)

    monkeypatch.setattr(edge_client, "dial", fake_dial)
    task = asyncio.create_task(process_next(store, make_settings()))
    await asyncio.sleep(0.05)
    assert dialed == ["call-1"]
    assert not task.done()  # dialed, now blocked on the completion Event

    store.done["call-1"].set()  # the WS finally would set this
    await asyncio.wait_for(task, 1.0)
    assert "call-1" not in store.jobs


async def test_put_recording_swaps_result_for_recording_and_sends_multipart(tmp_path, monkeypatch):
    import httpx

    wav = tmp_path / "rec.wav"
    wav.write_bytes(b"RIFFfake-audio")
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        seen["body"] = req.content
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def client_factory(*a, **kw):
        kw["transport"] = transport
        return real_client(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    await callback.put_recording(CALLBACK_URL, TOKEN, wav)

    assert seen["method"] == "PUT"
    assert seen["url"] == "http://backend.test/api/internal/shop-calls/call-1/recording"
    assert seen["auth"] == f"Bearer {TOKEN}"
    assert b'name="file"' in seen["body"] and b"RIFFfake-audio" in seen["body"]


async def test_worker_await_times_out_so_a_dead_call_cannot_wedge_the_queue(monkeypatch):
    settings = make_settings()
    settings.phone_max_call_s = 0
    monkeypatch.setattr(jobs, "FINALIZE_MARGIN_S", 0.05)
    store = JobStore()
    add_job(store)

    async def fake_dial(url, token, call_id, phone, *, sip=None):
        pass

    monkeypatch.setattr(edge_client, "dial", fake_dial)
    await asyncio.wait_for(process_next(store, settings), 1.0)  # returns though the Event never set
    assert "call-1" not in store.jobs


def test_opening_line_spoken_carrier_is_sanitized_but_not_html_escaped():
    from voice_service.profiles.shop_quote import opening_line

    line = opening_line("Tom & Jerry\nTrucking\x07\t" + "z" * 200)
    assert "\n" not in line and "\x07" not in line and "\t" not in line
    assert "Tom & Jerry Trucking" in line and "&amp;" not in line
    assert "z" * 61 not in line
    assert "the carrier" in opening_line(None) and "the carrier" in opening_line("  \n ")

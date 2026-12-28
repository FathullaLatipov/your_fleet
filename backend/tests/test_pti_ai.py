"""AI defect suggestions on inspections: Gemini gating + confirm/dismiss."""
import httpx
import pytest

from app.models import InspectionDefect, PreTripInspection, Vehicle
from app.services import gemini
from sqlalchemy import select
from tests.test_api import client  # noqa: F401
from tests.test_fleet import fleet_user


def test_gemini_without_key_is_unavailable(monkeypatch):
    # No GEMINI_API_KEY in the test settings -> no network call, "unreachable".
    monkeypatch.setattr(gemini.httpx, "post", lambda *a, **kw: pytest.fail("network call"))
    with pytest.raises(gemini.GeminiUnavailable):
        gemini.analyze_photo(b"\xff\xd8\xffdata", "Brakes")
    with pytest.raises(gemini.GeminiUnavailable):
        gemini.analyze_video(b"mp4", _ITEMS)


def _pti_with_ai(db, owner_id, vehicle_id, unit):
    pti = PreTripInspection(
        owner_user_id=owner_id, vehicle_id=vehicle_id, unit_number=unit,
        driver_name="Rick", inspection_type="pre", result="pass", defect_count=0,
        items=[
            {"key": "brakes", "label": "Brakes", "status": "ok", "note": "", "photos": ["/media/pti/x/a.jpg"],
             "ai": {"defect": True, "severity": "major", "description": "cracked brake line"}},
            {"key": "tires", "label": "Tires", "status": "ok", "note": "", "photos": []},
        ])
    db.add(pti)
    db.commit()
    return pti


class TestPtiAi:
    def test_confirm_creates_defect(self, client, db):
        u, h = fleet_user(client, db, "ai1@example.com")
        veh = Vehicle(owner_user_id=u.id, unit_number="07")
        db.add(veh); db.commit()
        pti = _pti_with_ai(db, u.id, veh.id, "07")

        r = client.post(f"/api/fleet/pti/{pti.id}/items/brakes/confirm", headers=h)
        assert r.status_code == 200
        body = r.json()
        assert body["result"] == "fail" and body["defect_count"] == 1
        brakes = next(i for i in body["items"] if i["key"] == "brakes")
        assert brakes["status"] == "defect" and "cracked brake line" in brakes["note"]
        assert "ai" not in brakes  # suggestion consumed
        d = db.execute(select(InspectionDefect).where(InspectionDefect.vehicle_id == veh.id)).scalar_one()
        assert d.source == "telegram_pti" and d.severity == "major"

    def test_dismiss_clears_suggestion(self, client, db):
        u, h = fleet_user(client, db, "ai2@example.com")
        veh = Vehicle(owner_user_id=u.id, unit_number="08")
        db.add(veh); db.commit()
        pti = _pti_with_ai(db, u.id, veh.id, "08")

        r = client.post(f"/api/fleet/pti/{pti.id}/items/brakes/dismiss", headers=h)
        assert r.status_code == 200
        brakes = next(i for i in r.json()["items"] if i["key"] == "brakes")
        assert "ai" not in brakes and brakes["status"] == "ok"
        assert db.execute(select(InspectionDefect).where(InspectionDefect.vehicle_id == veh.id)).first() is None

    def test_confirm_other_owner_404(self, client, db):
        u1, _ = fleet_user(client, db, "ai3a@example.com")
        _, h2 = fleet_user(client, db, "ai3b@example.com")
        veh = Vehicle(owner_user_id=u1.id, unit_number="09")
        db.add(veh); db.commit()
        pti = _pti_with_ai(db, u1.id, veh.id, "09")
        r = client.post(f"/api/fleet/pti/{pti.id}/items/brakes/confirm", headers=h2)
        assert r.status_code == 404


class _Resp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code, self._payload, self.text = status_code, payload, text

    def json(self):
        return self._payload


def _with_key(monkeypatch, resp):
    from app.config import Settings
    monkeypatch.setattr(gemini, "get_settings", lambda: Settings(gemini_api_key="k"))
    monkeypatch.setattr(gemini.httpx, "post", lambda *a, **kw: resp)


def test_clean_photo_still_returns_a_verdict(monkeypatch):
    answer = '{"seen": "a wheel and brake drum", "matches": true, "defect": false, "severity": null, "description": ""}'
    _with_key(monkeypatch, _Resp(200, {"candidates": [{"content": {"parts": [
        {"text": "thinking...", "thought": True}, {"text": answer}]}}]}))
    res = gemini.analyze_photo(b"\xff\xd8\xffdata", "Brakes")
    assert res == {"defect": False, "severity": None, "description": "",
                   "seen": "a wheel and brake drum", "matches": True}


def test_api_error_is_logged_not_silent(monkeypatch, caplog):
    _with_key(monkeypatch, _Resp(429, text="quota exceeded"))
    with caplog.at_level("WARNING"):
        with pytest.raises(gemini.GeminiUnavailable):
            gemini.analyze_photo(b"\xff\xd8\xffdata", "Brakes")
    assert "429" in caplog.text and "quota exceeded" in caplog.text


# --- service/config problem (raise) vs unusable 200 answer / media (None) ---

_PHOTO = b"\xff\xd8\xffdata"
_ITEMS = [{"key": "front", "label": "Front of truck"}]
# 404 is a wrong model name. A 400 depends on its body, see _CONFIG_400.
_UNREACHABLE = [201, 401, 403, 404, 429, 500, 503]


class _BadJson(_Resp):
    def json(self):
        raise ValueError("Expecting value")


def _error(status_code, message="Unable to process input image.",
           status="INVALID_ARGUMENT", reason=None):
    error = {"code": status_code, "message": message, "status": status}
    if reason:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                             "reason": reason}]
    return _Resp(status_code, {"error": error}, text=message)


# A 400 that is about our key or project, not about the media.
_CONFIG_400 = {
    "key-invalid-reason": _error(400, "API key expired.", reason="API_KEY_INVALID"),
    "unauthenticated": _error(400, "nope", status="UNAUTHENTICATED"),
    "permission-denied": _error(400, "nope", status="PERMISSION_DENIED"),
    "key-message": _error(400, "API Key Not Valid. Please pass a valid API key."),
}
# Everything else in the 4xx range is Gemini refusing what we sent.
_MEDIA_4XX = {
    "400-media": _error(400),
    "400-other-reason": _error(400, reason="FIELD_INVALID"),
    "400-no-body": _Resp(400, text="bad"),
    "400-not-json": _BadJson(400, text="<html>"),
    "400-odd-shape": _Resp(400, {"error": "bad"}),
    "400-odd-details": _Resp(400, {"error": {"status": ["x"], "details": ["x"], "message": 7}}),
    "413": _Resp(413, text="too large"),
    "415": _Resp(415, text="unsupported"),
}


@pytest.mark.parametrize("resp", _CONFIG_400.values(), ids=_CONFIG_400)
def test_analyze_photo_config_400_raises(monkeypatch, resp):
    _with_key(monkeypatch, resp)
    with pytest.raises(gemini.GeminiUnavailable):
        gemini.analyze_photo(_PHOTO, "Brakes")


@pytest.mark.parametrize("resp", _MEDIA_4XX.values(), ids=_MEDIA_4XX)
def test_analyze_photo_media_4xx_returns_none(monkeypatch, resp):
    _with_key(monkeypatch, resp)
    assert gemini.analyze_photo(_PHOTO, "Brakes") is None


def _answer(text):
    return _Resp(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def _raiser(exc):
    def boom(*a, **kw):
        raise exc
    return boom


@pytest.mark.parametrize("status", _UNREACHABLE)
def test_analyze_photo_unreachable_status_raises(monkeypatch, status):
    _with_key(monkeypatch, _Resp(status, text="nope"))
    with pytest.raises(gemini.GeminiUnavailable):
        gemini.analyze_photo(_PHOTO, "Brakes")


@pytest.mark.parametrize("exc", [httpx.ConnectError, httpx.ReadTimeout])
def test_analyze_photo_transport_error_raises_without_secrets(monkeypatch, caplog, exc):
    _with_key(monkeypatch, None)
    monkeypatch.setattr(gemini.httpx, "post", _raiser(exc("https://x/?key=SECRET-KEY")))
    with caplog.at_level("WARNING"):
        with pytest.raises(gemini.GeminiUnavailable) as err:
            gemini.analyze_photo(_PHOTO, "Brakes")
    assert "SECRET-KEY" not in caplog.text and "SECRET-KEY" not in str(err.value)
    assert exc.__name__ in caplog.text


@pytest.mark.parametrize("resp", [
    _BadJson(200), _answer("not json"), _answer("[1]"), _Resp(200, {}),
    _Resp(200, {"candidates": [{"content": {"parts": ["x"]}}]}),
], ids=["body-not-json", "text-not-json", "text-not-object",
        "no-candidates", "part-not-object"])
def test_analyze_photo_rejected_returns_none(monkeypatch, resp):
    _with_key(monkeypatch, resp)
    assert gemini.analyze_photo(_PHOTO, "Brakes") is None


def test_analyze_empty_media_returns_none(monkeypatch):
    _with_key(monkeypatch, None)
    monkeypatch.setattr(gemini.httpx, "post", lambda *a, **kw: pytest.fail("network call"))
    assert gemini.analyze_photo(b"", "Brakes") is None
    assert gemini.analyze_video(b"", _ITEMS) is None


def test_analyze_photo_success_returns_dict(monkeypatch):
    _with_key(monkeypatch, _answer(
        '{"seen": "a hose", "matches": true, "defect": true, "description": "leak"}'))
    assert gemini.analyze_photo(_PHOTO, "Brakes") == {
        "defect": True, "severity": "major", "description": "leak",
        "seen": "a hose", "matches": True}


_UP_URL = "https://upload.invalid/session"


def _start():
    r = _Resp(200)
    r.headers = {"x-goog-upload-url": _UP_URL}
    return r


def _file(state):
    return _Resp(200, {"file": {"name": "files/1", "uri": "u://1", "state": state}})


def _video(monkeypatch, start=None, fin=None, poll=None, generate=None):
    """Fake the three POSTs + the poll GET. An exception instance is raised."""
    replies = {"start": start or _start(), "fin": fin or _file("ACTIVE"),
               "poll": poll or _file("ACTIVE"), "generate": generate}

    def reply(step):
        r = replies[step]
        if isinstance(r, Exception):
            raise r
        if r is None:
            pytest.fail(f"unexpected {step} call")
        if not hasattr(r, "headers"):
            r.headers = {}
        return r

    def post(url, *a, **kw):
        if url == _UP_URL:
            return reply("fin")
        return reply("generate" if url.endswith(":generateContent") else "start")

    _with_key(monkeypatch, None)
    monkeypatch.setattr(gemini.httpx, "post", post)
    monkeypatch.setattr(gemini.httpx, "get", lambda *a, **kw: reply("poll"))
    monkeypatch.setattr(gemini.time, "sleep", lambda s: None)


@pytest.mark.parametrize("fail", [
    {"start": httpx.ConnectError("x")},
    {"start": _Resp(503, text="down")},
    {"fin": httpx.WriteTimeout("x")},
    {"fin": _Resp(429, text="quota")},
    {"fin": _file("PROCESSING"), "poll": httpx.ReadTimeout("x")},
    {"fin": _file("PROCESSING"), "poll": _Resp(500, {}, text="down")},
    {"generate": httpx.ConnectError("x")},
    {"generate": _Resp(503, text="down")},
    {"generate": _Resp(403, text="denied")},
    {"start": _CONFIG_400["key-invalid-reason"]},
    {"fin": _CONFIG_400["key-invalid-reason"]},
    {"generate": _CONFIG_400["key-invalid-reason"]},
    {"generate": _Resp(404, text="no model")},
], ids=["start-transport", "start-503", "finalize-transport", "finalize-429",
        "poll-transport", "poll-500", "generate-transport", "generate-503",
        "generate-403", "start-400", "finalize-400", "generate-400",
        "generate-404"])
def test_analyze_video_unreachable_raises(monkeypatch, fail):
    _video(monkeypatch, **fail)
    with pytest.raises(gemini.GeminiUnavailable):
        gemini.analyze_video(b"mp4", _ITEMS)


@pytest.mark.parametrize("fail", [
    {"start": _Resp(200)},  # no upload URL
    {"fin": _BadJson(200)},
    {"fin": _Resp(200, ["x"])},
    {"fin": _file("FAILED")},
    {"fin": _file("PROCESSING"), "poll": _file("FAILED")},
    {"fin": _file("PROCESSING"), "poll": _file("PROCESSING")},  # times out
    {"generate": _BadJson(200)},
    {"generate": _answer("{}")},
    {"generate": _answer('{"items": []}')},
    {"generate": _answer('{"items": [{"key": ["front"]}]}')},
    {"start": _error(400)},
    {"fin": _error(400)},
    {"fin": _Resp(413, text="too large")},
    {"generate": _error(400)},
    {"generate": _Resp(415, text="unsupported")},
], ids=["start-no-url", "finalize-not-json",
        "finalize-not-object", "failed", "poll-failed", "poll-timeout",
        "generate-not-json", "generate-no-items", "generate-empty-items",
        "generate-unhashable-key", "start-400", "finalize-400", "finalize-413",
        "generate-400", "generate-415"])
def test_analyze_video_rejected_returns_none(monkeypatch, fail):
    _video(monkeypatch, **fail)
    assert gemini.analyze_video(b"mp4", _ITEMS) is None


def _poll_once(monkeypatch, resp):
    _video(monkeypatch, fin=_file("PROCESSING"))
    polls = []

    def get(*a, **kw):
        polls.append(1)
        return resp
    monkeypatch.setattr(gemini.httpx, "get", get)
    return polls


@pytest.mark.parametrize("resp", [_CONFIG_400["key-invalid-reason"], _Resp(404, {}, text="gone")],
                         ids=["config-400", "404"])
def test_analyze_video_poll_error_raises_at_once(monkeypatch, resp):
    polls = _poll_once(monkeypatch, resp)
    with pytest.raises(gemini.GeminiUnavailable):
        gemini.analyze_video(b"mp4", _ITEMS)
    assert len(polls) == 1


def test_analyze_video_poll_media_400_returns_none_at_once(monkeypatch):
    polls = _poll_once(monkeypatch, _error(400))
    assert gemini.analyze_video(b"mp4", _ITEMS) is None
    assert len(polls) == 1


def test_analyze_video_success_returns_findings(monkeypatch):
    _video(monkeypatch, fin=_file("PROCESSING"), generate=_answer(
        '{"items": [{"key": "front", "seen": "bumper", "matches": true, "defect": false}]}'))
    assert gemini.analyze_video(b"mp4", _ITEMS) == {"front": {
        "defect": False, "severity": None, "description": "",
        "seen": "bumper", "matches": True}}


def test_background_review_keeps_clean_verdicts(db, monkeypatch, tmp_path):
    from app.api import tg as tg_api

    owner = fleet_user_row(db, "ai-bg@example.com")
    (tmp_path / "pti" / "x").mkdir(parents=True)
    (tmp_path / "pti" / "x" / "a.jpg").write_bytes(b"\xff\xd8\xffdata")
    pti = PreTripInspection(
        owner_user_id=owner.id, driver_name="Rick", inspection_type="pre",
        result="pass", defect_count=0,
        items=[
            {"key": "brakes", "label": "Brakes", "status": "ok", "note": "", "photos": ["/media/pti/x/a.jpg"]},
            {"key": "tires", "label": "Tires", "status": "ok", "note": "", "photos": []},
        ])
    db.add(pti)
    db.commit()

    class _S:
        media_dir = str(tmp_path)

    monkeypatch.setattr(tg_api, "get_settings", lambda: _S())
    clean = {"defect": False, "severity": None, "description": "", "seen": "a wheel", "matches": True}
    monkeypatch.setattr(tg_api.gemini, "analyze_photo", lambda *a, **kw: dict(clean))

    assert tg_api._fill_photo_ai(pti) is True
    db.commit()
    db.refresh(pti)
    brakes, tires = pti.items
    assert brakes["ai"] == clean          # reviewed and clean -> still recorded
    assert "ai" not in tires              # no photo -> nothing to review
    assert pti.result == "pass" and pti.defect_count == 0


def fleet_user_row(db, email):
    from app.models import UserRole
    from tests.test_api import make_user
    return make_user(db, email, role=UserRole.FLEET_MANAGER)

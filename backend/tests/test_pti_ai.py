"""AI defect suggestions on inspections: Gemini gating + confirm/dismiss."""
from app.models import InspectionDefect, PreTripInspection, Vehicle
from app.services import gemini
from sqlalchemy import select
from tests.test_api import client  # noqa: F401
from tests.test_fleet import fleet_user


def test_gemini_idle_without_key_returns_none():
    # No GEMINI_API_KEY in the test settings -> no network call, no suggestion.
    assert gemini.analyze_photo(b"\xff\xd8\xffdata", "Brakes") is None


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
        assert gemini.analyze_photo(b"\xff\xd8\xffdata", "Brakes") is None
    assert "429" in caplog.text and "quota exceeded" in caplog.text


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

    class _Session:
        def __enter__(self):
            return db

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tg_api, "get_settings", lambda: _S())
    monkeypatch.setattr(tg_api, "SessionLocal", lambda: _Session())
    clean = {"defect": False, "severity": None, "description": "", "seen": "a wheel", "matches": True}
    monkeypatch.setattr(tg_api.gemini, "analyze_photo", lambda *a, **kw: dict(clean))

    tg_api._analyze_pti(pti.id)
    db.refresh(pti)
    brakes, tires = pti.items
    assert brakes["ai"] == clean          # reviewed and clean -> still recorded
    assert "ai" not in tires              # no photo -> nothing to review
    assert pti.result == "pass" and pti.defect_count == 0


def fleet_user_row(db, email):
    from app.models import UserRole
    from tests.test_api import make_user
    return make_user(db, email, role=UserRole.FLEET_MANAGER)

"""Telegram Mini App (PTI web app): initData auth, context, submit with photos."""
import hashlib
import hmac
import json
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from app.config import Settings
from app.models import (
    FleetDriver,
    InspectionDefect,
    PreTripInspection,
    PtiToken,
    TelegramLink,
    Trailer,
    Vehicle,
    utcnow,
)
from sqlalchemy import select
from tests.test_api import client  # noqa: F401
from tests.test_fleet import fleet_user

TOKEN = "123456:TEST_BOT_TOKEN_abcdef"


def mint_token(db, owner_id, chat_id=4242, name="Rick", ttl_hours=3):
    tok = PtiToken(token=f"tok-{chat_id}-{int(time.time()*1000)}", owner_user_id=owner_id,
                   chat_id=chat_id, driver_name=name,
                   expires_at=utcnow() + timedelta(hours=ttl_hours))
    db.add(tok); db.commit()
    return tok.token


def make_init_data(user_id: int, name: str = "Rick") -> str:
    fields = {
        "user": json.dumps({"id": user_id, "first_name": name}),
        "auth_date": str(int(time.time())),
        "query_id": "AAEx",
    }
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class TestTgWebApp:
    def test_context_returns_trucks_and_checklist(self, client, db, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        u, _ = fleet_user(client, db, "tgw1@example.com")
        db.add(Vehicle(owner_user_id=u.id, unit_number="043"))
        db.add(TelegramLink(chat_id=4242, owner_user_id=u.id, driver_name="Rick"))
        db.commit()
        r = client.post("/api/tg/context", data={"init_data": make_init_data(4242)})
        assert r.status_code == 200
        body = r.json()
        assert body["driver_name"] == "Rick"
        assert any(t["unit_number"] == "043" for t in body["trucks"])
        assert len(body["checklist"]) >= 5

    def test_invalid_init_data_rejected(self, client, db, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        r = client.post("/api/tg/context", data={"init_data": "user=%7B%7D&hash=bad"})
        assert r.status_code == 401

    def test_not_linked_is_403(self, client, db, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        r = client.post("/api/tg/context", data={"init_data": make_init_data(9999)})
        assert r.status_code == 403 and r.json()["detail"] == "not_linked"

    def test_submit_saves_pti_photo_and_defect(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgw2@example.com")
        veh = Vehicle(owner_user_id=u.id, unit_number="07")
        db.add(veh)
        db.add(TelegramLink(chat_id=5555, owner_user_id=u.id, driver_name="Sam"))
        db.commit()
        payload = {
            "vehicle_id": str(veh.id), "inspection_type": "pre", "overall": "found_issue",
            "items": [
                {"key": "brakes", "label": "Brakes", "status": "defect", "note": "soft pedal"},
                {"key": "tires", "label": "Tires", "status": "ok"},
            ],
        }
        r = client.post("/api/tg/submit",
                        data={"init_data": make_init_data(5555), "payload": json.dumps(payload)},
                        files=[("photos", ("brakes__0.jpg", b"\xff\xd8\xff\xe0jpegdata", "image/jpeg"))])
        assert r.status_code == 200, r.text
        assert r.json()["result"] == "fail" and r.json()["defects"] == 1 and r.json()["photos"] == 1

        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.unit_number == "07" and pti.result == "fail" and pti.inspection_type == "pre"
        brakes = next(i for i in pti.items if i["key"] == "brakes")
        assert brakes["status"] == "defect" and brakes["photos"] and brakes["photos"][0].startswith("/media/pti/")
        # Stored under a server-generated name (not the client filename) and ends .jpg.
        stored_name = Path(brakes["photos"][0]).name
        assert stored_name.endswith(".jpg") and "brakes__0" not in stored_name
        assert (tmp_path / "pti" / str(pti.id) / stored_name).exists()
        # Defect created on the truck.
        d = db.execute(select(InspectionDefect).where(InspectionDefect.vehicle_id == veh.id)).scalar_one()
        assert d.source == "telegram_pti" and "soft pedal" in (d.comment or "")

    def test_video_analysis_attaches_ai_findings(self, client, db, monkeypatch, tmp_path):
        from app.api import tg
        from app.services import telegram as tgsvc
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgvid@example.com")
        pti = PreTripInspection(owner_user_id=u.id, unit_number="104", driver_name="Rick",
                                chat_id=909, inspection_type="pre", mode="video",
                                result="pass", defect_count=0, items=[])
        db.add(pti); db.commit(); db.refresh(pti)
        vdir = tmp_path / "pti" / str(pti.id); vdir.mkdir(parents=True)
        (vdir / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42moovdata")
        pti.video_path = f"/media/pti/{pti.id}/clip.mp4"; db.commit()

        key = tgsvc.PTI_ITEMS[3]["key"]  # left_steer
        captured = {}
        def fake_analyze_video(data, items, mime="video/mp4"):
            captured["mime"] = mime; captured["n"] = len(items)
            return {key: {"defect": True, "severity": "major",
                          "description": "flat left steer", "seen": "a flat tire", "matches": True}}
        monkeypatch.setattr("app.services.gemini.analyze_video", fake_analyze_video)

        assert tg._fill_video_ai(pti) is True
        db.commit()

        db.expire_all()
        pti = db.get(PreTripInspection, pti.id)
        assert len(pti.items) == len(tgsvc.PTI_ITEMS)       # full checklist built
        flagged = next(i for i in pti.items if i["key"] == key)
        assert flagged["ai"]["defect"] is True and flagged["status"] == "ok"  # suggestion, not confirmed
        assert captured["mime"] == "video/mp4"

    def test_submit_all_ok_passes(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgw3@example.com")
        veh = Vehicle(owner_user_id=u.id, unit_number="88")
        db.add(veh)
        db.add(TelegramLink(chat_id=6666, owner_user_id=u.id, driver_name="Lee"))
        db.commit()
        payload = {"vehicle_id": str(veh.id), "inspection_type": "post", "overall": "all_good",
                   "items": [{"key": "tires", "label": "Tires", "status": "ok"}]}
        r = client.post("/api/tg/submit",
                        data={"init_data": make_init_data(6666), "payload": json.dumps(payload)})
        assert r.status_code == 200 and r.json()["result"] == "pass"
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.inspection_type == "post"
        # The response is the driver's own flags; finalize_pti (run after it) stores
        # the fail-closed verdict: the unphotographed part and all required ones.
        from app.services.telegram import PTI_ITEMS
        assert pti.result == "fail" and pti.defect_count == len(PTI_ITEMS) + 1

    def test_submit_rejects_non_image_upload(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgw4@example.com")
        veh = Vehicle(owner_user_id=u.id, unit_number="42")
        db.add(veh)
        db.add(TelegramLink(chat_id=7777, owner_user_id=u.id, driver_name="X"))
        db.commit()
        payload = {"vehicle_id": str(veh.id), "inspection_type": "pre", "overall": "all_good",
                   "items": [{"key": "brakes", "label": "Brakes", "status": "ok"}]}
        r = client.post("/api/tg/submit",
                        data={"init_data": make_init_data(7777), "payload": json.dumps(payload)},
                        files=[("photos", ("brakes__0.html", b"<script>alert(1)</script>", "text/html"))])
        assert r.status_code == 200 and r.json()["photos"] == 0  # not an image -> rejected
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert all(not i["photos"] for i in pti.items)
        # Nothing written to disk.
        assert not (tmp_path / "pti" / str(pti.id)).exists() or not any((tmp_path / "pti" / str(pti.id)).iterdir())


class TestTgTokenFlow:
    """Tokenized-link entry (group + private): context, submit, report."""

    def test_context_via_token_returns_trucks_and_trailers(self, client, db):
        u, _ = fleet_user(client, db, "tgt1@example.com")
        db.add(Vehicle(owner_user_id=u.id, unit_number="104"))
        db.add(Trailer(owner_user_id=u.id, unit_number="50"))
        db.commit()
        tok = mint_token(db, u.id, chat_id=-9001, name="Jay")
        r = client.post("/api/tg/context", data={"t": tok})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["driver_name"] == "Jay"
        assert any(t["unit_number"] == "104" for t in body["trucks"])
        assert any(t["unit_number"] == "50" for t in body["trailers"])
        assert body["checklist"][0]["example"].startswith("/pti/")

    def test_context_expired_token_401(self, client, db):
        u, _ = fleet_user(client, db, "tgt2@example.com")
        tok = mint_token(db, u.id, chat_id=-9002, ttl_hours=-1)  # already expired
        r = client.post("/api/tg/context", data={"t": tok})
        assert r.status_code == 401

    def test_context_forged_token_401(self, client, db):
        fleet_user(client, db, "tgt3@example.com")
        r = client.post("/api/tg/context", data={"t": "does-not-exist"})
        assert r.status_code == 401

    def test_submit_via_token_persists_location_trailer_and_marks_used(
            self, client, db, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgt4@example.com")
        veh = Vehicle(owner_user_id=u.id, unit_number="104")
        trl = Trailer(owner_user_id=u.id, unit_number="50")
        db.add_all([veh, trl]); db.commit()
        tok = mint_token(db, u.id, chat_id=-9004, name="Jay")
        payload = {"vehicle_id": str(veh.id), "trailer_id": str(trl.id), "mode": "photo",
                   "driver_name": "Jamshid", "inspection_type": "pre", "overall": "all_good",
                   "lat": 40.71, "lng": -74.0, "location_label": "Newark, NJ",
                   "items": [{"key": "front", "label": "Front of truck", "status": "ok"}]}
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)})
        assert r.status_code == 200, r.text
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.driver_name == "Jamshid" and pti.trailer_unit == "50"
        assert pti.lat == 40.71 and pti.lng == -74.0 and pti.location_label == "Newark, NJ"
        # Token spent.
        spent = db.execute(select(PtiToken).where(PtiToken.token == tok)).scalar_one()
        assert spent.used_at is not None

    def test_submit_crosstenant_trailer_404(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgt5a@example.com")
        other, _ = fleet_user(client, db, "tgt5b@example.com")
        their_trailer = Trailer(owner_user_id=other.id, unit_number="99")
        db.add(their_trailer); db.commit()
        tok = mint_token(db, u.id, chat_id=-9005)
        payload = {"trailer_id": str(their_trailer.id), "inspection_type": "pre",
                   "overall": "all_good", "items": []}
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)})
        assert r.status_code == 404

    def test_submit_without_location_ok(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgt6@example.com")
        tok = mint_token(db, u.id, chat_id=-9006)
        payload = {"inspection_type": "pre", "overall": "all_good",
                   "items": [{"key": "front", "label": "Front", "status": "ok"}]}
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)})
        assert r.status_code == 200
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.lat is None and pti.lng is None

    def test_submit_matches_and_links_truck_trailer_and_driver(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgt8@example.com")
        veh = Vehicle(owner_user_id=u.id, unit_number="080")
        trl = Trailer(owner_user_id=u.id, unit_number="50")
        drv = FleetDriver(owner_user_id=u.id, name="Fathulla Latipov")
        db.add_all([veh, trl, drv]); db.commit()
        tok = mint_token(db, u.id, chat_id=-9008)
        payload = {"truck_unit": "080", "trailer_unit": "50", "driver_name": "fathulla latipov",
                   "inspection_type": "pre", "overall": "all_good", "items": []}
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)})
        assert r.status_code == 200, r.text
        db.refresh(trl); db.refresh(drv)
        assert trl.assigned_vehicle_id == veh.id   # trailer hooked to the matched truck
        assert drv.assigned_vehicle_id == veh.id    # driver assigned to the matched truck
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.vehicle_id == veh.id and pti.trailer_unit == "50"

    def test_submit_stores_typed_units_when_no_fleet_match(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgt9@example.com")
        tok = mint_token(db, u.id, chat_id=-9009)
        payload = {"truck_unit": "999", "trailer_unit": "T-7", "driver_name": "Nobody",
                   "inspection_type": "pre", "overall": "all_good", "items": []}
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)})
        assert r.status_code == 200
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.vehicle_id is None and pti.unit_number == "999" and pti.trailer_unit == "T-7"

    def test_submit_accepts_walkaround_video(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgt11@example.com")
        tok = mint_token(db, u.id, chat_id=-9011)
        payload = {"mode": "video", "inspection_type": "pre", "overall": "all_good", "items": []}
        mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00moovdata"
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)},
                        files=[("video", ("walk.mp4", mp4, "video/mp4"))])
        assert r.status_code == 200, r.text
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.mode == "video" and pti.video_path and pti.video_path.endswith(".mp4")
        assert (tmp_path / "pti" / str(pti.id) / Path(pti.video_path).name).exists()

    def test_submit_rejects_non_video_as_video(self, client, db, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        u, _ = fleet_user(client, db, "tgt12@example.com")
        tok = mint_token(db, u.id, chat_id=-9012)
        payload = {"mode": "video", "inspection_type": "pre", "overall": "all_good", "items": []}
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)},
                        files=[("video", ("x.html", b"<script>alert(1)</script>", "text/html"))])
        assert r.status_code == 200
        pti = db.execute(select(PreTripInspection).where(PreTripInspection.owner_user_id == u.id)).scalar_one()
        assert pti.video_path is None  # not a real video -> nothing stored

    def test_report_valid_and_bad_sig(self, client, db):
        from app.api.tg import report_sig
        u, _ = fleet_user(client, db, "tgt7@example.com")
        pti = PreTripInspection(owner_user_id=u.id, unit_number="104", driver_name="Jay",
                                inspection_type="pre", result="pass", defect_count=0, items=[])
        db.add(pti); db.commit()
        good = client.get(f"/api/tg/report/{pti.id}", params={"k": report_sig(pti.id)})
        assert good.status_code == 200 and good.json()["unit_number"] == "104"
        bad = client.get(f"/api/tg/report/{pti.id}", params={"k": "wrong"})
        assert bad.status_code == 403


class TestSubmitTriggersFinalize:
    """Submit hands the verdict to finalize_pti; it only acks the chat itself."""

    MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00moovdata"

    def _wire(self, monkeypatch, tmp_path, gemini_on=True):
        """Record what submit does, in order, instead of running it."""
        calls = []

        class _Chat:
            def send_message(self, chat_id, text, buttons=None):
                calls.append(("message", chat_id, text))

            def send_link_button(self, chat_id, text, button_text, url):
                calls.append(("link", chat_id, text))

        monkeypatch.setattr("app.api.tg.get_settings",
                            lambda: type("S", (), {"media_dir": str(tmp_path)})())
        monkeypatch.setattr("app.services.gemini.is_configured", lambda: gemini_on)
        monkeypatch.setattr("app.services.telegram.make_client", lambda: _Chat())
        monkeypatch.setattr("app.api.tg.finalize_pti",
                            lambda pti_id: calls.append(("finalize", pti_id)))
        monkeypatch.setattr("app.api.tg._post_back",
                            lambda *a: calls.append(("post_back",)), raising=False)
        return calls

    def _submit(self, client, db, email, chat_id, mode="photo", files=None):
        u, _ = fleet_user(client, db, email)
        tok = mint_token(db, u.id, chat_id=chat_id)
        payload = {"mode": mode, "inspection_type": "pre", "overall": "all_good",
                   "items": [{"key": "front", "label": "Front", "status": "ok"}]}
        r = client.post("/api/tg/submit",
                        data={"t": tok, "payload": json.dumps(payload)}, files=files)
        assert r.status_code == 200, r.text
        pti = db.execute(select(PreTripInspection).where(
            PreTripInspection.owner_user_id == u.id)).scalar_one()
        return r.json(), pti

    def test_submit_schedules_finalize_and_acks(self, client, db, monkeypatch, tmp_path):
        calls = self._wire(monkeypatch, tmp_path)
        photo = ("photos", ("front__0.jpg", b"\xff\xd8\xff\xe0jpegdata", "image/jpeg"))
        body, pti = self._submit(client, db, "fin1@example.com", -9101, files=[photo])
        assert [c[0] for c in calls] == ["message", "finalize"]  # ack first, no _post_back
        assert calls[0][1] == -9101 and "Analyzing" in calls[0][2]
        assert calls[1][1] == pti.id
        assert body == {"ok": True, "result": "pass", "defects": 0, "photos": 1,
                        "awaiting_video": False, "analyzing": True}

    def test_submit_finalizes_without_gemini(self, client, db, monkeypatch, tmp_path):
        # finalize_pti posts the driver-flag verdict itself when AI is off.
        calls = self._wire(monkeypatch, tmp_path, gemini_on=False)
        body, pti = self._submit(client, db, "fin2@example.com", -9102)
        assert calls[-1] == ("finalize", pti.id)
        assert body["analyzing"] is False
        assert "Analyzing" not in calls[0][2]  # don't promise a review that won't run

    def test_submit_with_clip_schedules_finalize(self, client, db, monkeypatch, tmp_path):
        calls = self._wire(monkeypatch, tmp_path)
        clip = ("video", ("walk.mp4", self.MP4, "video/mp4"))
        _, pti = self._submit(client, db, "fin3@example.com", -9103, mode="video", files=[clip])
        assert [c[0] for c in calls] == ["message", "finalize"]
        assert calls[1][1] == pti.id

    def test_submit_awaiting_video_defers(self, client, db, monkeypatch, tmp_path):
        calls = self._wire(monkeypatch, tmp_path)
        body, _ = self._submit(client, db, "fin4@example.com", -9104, mode="video")
        assert body["awaiting_video"] is True
        assert calls == []

    def test_failed_ack_does_not_block_finalize(self, client, db, monkeypatch, tmp_path):
        calls = self._wire(monkeypatch, tmp_path)

        def no_token():
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not set.")

        monkeypatch.setattr("app.services.telegram.make_client", no_token)
        _, pti = self._submit(client, db, "fin5@example.com", -9105)
        assert calls == [("finalize", pti.id)]


class TestSubmitStoresPending:
    """Submit never stores a terminal verdict: finalize_pti writes the gated one."""

    def _wire(self, monkeypatch, tmp_path):
        monkeypatch.setattr("app.api.tg.get_settings", lambda: Settings(
            media_dir=str(tmp_path), jwt_secret="test-secret",
            frontend_url="https://fleet.test/"))
        monkeypatch.setattr("app.services.gemini.is_configured", lambda: False)
        posts = []
        monkeypatch.setattr("app.services.telegram.make_client", lambda: object())
        monkeypatch.setattr("app.services.telegram.send_analyzing_ack", lambda *a: None)
        monkeypatch.setattr("app.services.telegram.post_result",
                            lambda client, chat_id, text, url: posts.append(text))
        return posts

    def _submit(self, client, db, email, chat_id, items, overall="all_good"):
        u, _ = fleet_user(client, db, email)
        veh = Vehicle(owner_user_id=u.id, unit_number="31")
        db.add(veh); db.commit()
        tok = mint_token(db, u.id, chat_id=chat_id)
        payload = {"vehicle_id": str(veh.id), "inspection_type": "pre",
                   "overall": overall, "items": items}
        r = client.post("/api/tg/submit", data={"t": tok, "payload": json.dumps(payload)})
        assert r.status_code == 200, r.text
        pti = db.execute(select(PreTripInspection).where(
            PreTripInspection.owner_user_id == u.id)).scalar_one()
        return r.json(), pti

    def test_submit_stores_pending(self, client, db, monkeypatch, tmp_path):
        self._wire(monkeypatch, tmp_path)
        monkeypatch.setattr("app.api.tg.finalize_pti", lambda pti_id: None)
        monkeypatch.setattr("app.api.tg._ack", lambda chat_id: None)
        body, pti = self._submit(client, db, "pend1@example.com", -9201, [
            {"key": "front", "label": "Front", "status": "defect"},
            {"key": "tires", "label": "Tires", "status": "ok"}])
        assert pti.result == "pending" and pti.defect_count == 0
        assert body["result"] == "fail" and body["defects"] == 1

    def test_submit_without_chat_still_finalizes(self, client, db, monkeypatch, tmp_path):
        posts = self._wire(monkeypatch, tmp_path)
        monkeypatch.setattr("app.api.tg._ack",
                            lambda chat_id: pytest.fail("acked a missing chat"))
        _, pti = self._submit(client, db, "pend2@example.com", 0, [])
        assert pti.result == "fail" and posts == []  # nothing captured: fail closed

    def test_found_issue_adds_synthetic_item_and_no_defect_row(
            self, client, db, monkeypatch, tmp_path):
        posts = self._wire(monkeypatch, tmp_path)
        body, pti = self._submit(client, db, "pend3@example.com", -9203, [
            {"key": "front", "label": "Front", "status": "ok"}], overall="found_issue")
        assert body["result"] == "fail" and body["defects"] == 0
        report = next(i for i in pti.items if i["key"] == "__driver_report__")
        assert report == {"key": "__driver_report__", "label": "Driver report",
                          "status": "defect", "note": "Driver reported an issue.",
                          "photos": []}
        assert db.execute(select(InspectionDefect).where(
            InspectionDefect.pti_id == pti.id)).first() is None
        # finalize_pti ran (AI off) once the response was sent.
        assert pti.result == "fail"
        assert "❌" in posts[0] and "Driver report" in posts[0]

    def test_found_issue_with_only_a_skipped_part_keeps_the_driver_report(
            self, client, db, monkeypatch, tmp_path):
        from app.api import tg
        posts = self._wire(monkeypatch, tmp_path)
        _, pti = self._submit(client, db, "pend4@example.com", -9204, [
            {"key": "front", "label": "Front", "status": "skipped"}], overall="found_issue")
        assert [i["key"] for i in pti.items] == ["front", "__driver_report__"]
        v = tg._verdict(pti, False)
        assert [f["label"] for f in v.failing] == ["Driver report"]
        assert "Front" in v.uncaptured and "Driver report" not in v.uncaptured
        assert "Driver report" in posts[0]

    def test_found_issue_with_a_real_defect_adds_no_synthetic_item(
            self, client, db, monkeypatch, tmp_path):
        self._wire(monkeypatch, tmp_path)
        _, pti = self._submit(client, db, "pend6@example.com", -9206, [
            {"key": "front", "label": "Front", "status": "defect"},
            {"key": "gauges", "label": "Gauges", "status": "skipped"}], overall="found_issue")
        assert [i["key"] for i in pti.items] == ["front", "gauges"]

    def test_report_returns_pending(self, client, db):
        from app.api.tg import report_sig
        u, _ = fleet_user(client, db, "pend5@example.com")
        pti = PreTripInspection(owner_user_id=u.id, unit_number="104", driver_name="Jay",
                                inspection_type="pre", result="pending", defect_count=0, items=[])
        db.add(pti); db.commit()
        r = client.get(f"/api/tg/report/{pti.id}", params={"k": report_sig(pti.id)})
        assert r.status_code == 200 and r.json()["result"] == "pending"

"""Telegram bot: linking drivers and launching the Mini App. The inspection
itself runs in the web app (see test_tg_webapp)."""
from app.models import (
    DriverLinkCode,
    FleetDriver,
    PreTripInspection,
    PtiToken,
    TelegramLink,
    Vehicle,
)
from app.services import telegram as tg
from sqlalchemy import select
from tests.test_api import client  # noqa: F401
from tests.test_fleet import add_vehicle, fleet_user


class FakeClient:
    def __init__(self, file_bytes=b""):
        self.sent = []       # (chat_id, text)
        self.webapps = []    # (chat_id, url)
        self.links = []      # (chat_id, url) from send_link_button
        self.buttons = []    # (chat_id, callback_data) from send_inline
        self.file_bytes = file_bytes
        self.downloaded = []  # file_paths requested via download_file

    def send_inline(self, chat_id, text, rows):
        self.sent.append((chat_id, text))
        for row in rows:
            for b in row:
                if "web_app" in b:
                    self.webapps.append((chat_id, b["web_app"]["url"]))
                elif "callback_data" in b:
                    self.buttons.append((chat_id, b["callback_data"]))

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text))

    def send_webapp_button(self, chat_id, text, button_text, url):
        self.sent.append((chat_id, text))
        self.webapps.append((chat_id, url))

    def send_link_button(self, chat_id, text, button_text, url):
        self.sent.append((chat_id, text))
        self.links.append((chat_id, url))

    def get_file(self, file_id):
        return {"file_id": file_id, "file_path": "videos/clip_0.mp4"}

    def download_file(self, file_path):
        self.downloaded.append(file_path)
        return self.file_bytes

    def answer_callback(self, *a, **k):
        pass


def _msg(uid, chat_id, text, uname="rick", chat_type="private"):
    return {"update_id": uid, "message": {"chat": {"id": chat_id, "type": chat_type},
            "from": {"first_name": "Rick", "username": uname}, "text": text}}


# A real minimal MP4 container head (ftyp box) so _video_ext accepts it.
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00moovdata"


def _video_msg(uid, chat_id, file_size=1000, mime="video/mp4", chat_type="private"):
    return {"update_id": uid, "message": {"chat": {"id": chat_id, "type": chat_type},
            "from": {"first_name": "Rick", "username": "rick"},
            "video": {"file_id": "vid123", "file_size": file_size, "mime_type": mime}}}


def _awaiting_video_pti(db, owner_id, chat_id, tg_user_id=None):
    pti = PreTripInspection(owner_user_id=owner_id, unit_number="104", driver_name="Rick",
                            chat_id=chat_id, tg_user_id=tg_user_id, inspection_type="pre",
                            mode="video", result="pass", defect_count=0, items=[])
    db.add(pti); db.commit(); db.refresh(pti)
    return pti


class TestWalkaroundVideo:
    def test_video_message_attaches_to_awaiting_inspection(self, client, db):
        u, _ = fleet_user(client, db, "vid1@example.com")
        db.add(TelegramLink(chat_id=4001, owner_user_id=u.id, driver_name="Rick")); db.commit()
        pti = _awaiting_video_pti(db, u.id, 4001)
        fc = FakeClient(file_bytes=MP4_BYTES); states: dict = {}
        tg.handle_update(db, states, _video_msg(1, 4001), fc)
        db.refresh(pti)
        assert pti.video_path and pti.video_path.endswith(".mp4")
        assert fc.downloaded == ["videos/clip_0.mp4"]
        assert fc.links and fc.links[0][0] == 4001  # result posted with report link

    def test_video_without_awaiting_inspection_is_handled(self, client, db):
        u, _ = fleet_user(client, db, "vid2@example.com")
        db.add(TelegramLink(chat_id=4002, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(file_bytes=MP4_BYTES); states: dict = {}
        tg.handle_update(db, states, _video_msg(1, 4002), fc)
        assert fc.sent and not fc.downloaded  # friendly reply, nothing stored

    def test_oversize_video_rejected(self, client, db):
        u, _ = fleet_user(client, db, "vid3@example.com")
        db.add(TelegramLink(chat_id=4003, owner_user_id=u.id, driver_name="Rick")); db.commit()
        pti = _awaiting_video_pti(db, u.id, 4003)
        fc = FakeClient(file_bytes=MP4_BYTES); states: dict = {}
        tg.handle_update(db, states, _video_msg(1, 4003, file_size=25_000_000), fc)
        db.refresh(pti)
        assert pti.video_path is None and not fc.downloaded
        assert any("20 MB" in t or "shorter" in t for _, t in fc.sent)

    def test_video_in_group_only_attaches_to_same_senders_inspection(self, client, db):
        # Two drivers have open video inspections in the same group chat. A video
        # from driver B must not land on driver A's inspection.
        u, _ = fleet_user(client, db, "vid5@example.com")
        db.add(TelegramLink(chat_id=-100700, owner_user_id=u.id, driver_name="Rick")); db.commit()
        a = _awaiting_video_pti(db, u.id, -100700, tg_user_id=111)
        b = _awaiting_video_pti(db, u.id, -100700, tg_user_id=222)
        fc = FakeClient(file_bytes=MP4_BYTES); states: dict = {}
        msg = _video_msg(1, -100700, chat_type="supergroup")
        msg["message"]["from"]["id"] = 222  # driver B sends the clip
        tg.handle_update(db, states, msg, fc)
        db.refresh(a); db.refresh(b)
        assert b.video_path is not None  # attached to B's inspection
        assert a.video_path is None      # A's inspection untouched

    def test_video_document_with_video_mime_is_accepted(self, client, db):
        u, _ = fleet_user(client, db, "vid4@example.com")
        db.add(TelegramLink(chat_id=4004, owner_user_id=u.id, driver_name="Rick")); db.commit()
        pti = _awaiting_video_pti(db, u.id, 4004)
        fc = FakeClient(file_bytes=MP4_BYTES); states: dict = {}
        msg = {"update_id": 1, "message": {"chat": {"id": 4004, "type": "private"},
               "from": {"first_name": "Rick"},
               "document": {"file_id": "doc1", "file_size": 2000, "mime_type": "video/quicktime"}}}
        tg.handle_update(db, states, msg, fc)
        db.refresh(pti)
        assert pti.video_path is not None


class TestTelegramLinking:
    def test_start_links_and_offers_webapp(self, client, db):
        u, _ = fleet_user(client, db, "tg1@example.com")
        db.add(DriverLinkCode(owner_user_id=u.id, code="ABCD2345")); db.commit()
        fc = FakeClient(); states: dict = {}; chat = 555
        tg.handle_update(db, states, _msg(1, chat, "/start ABCD2345"), fc)
        link = db.execute(select(TelegramLink).where(TelegramLink.chat_id == chat)).scalar_one()
        assert link.owner_user_id == u.id and link.driver_name == "Rick"
        assert fc.webapps and fc.webapps[0][0] == chat  # offered the inspection web app

    def test_pti_without_link_prompts_connect(self, client, db):
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 123, "/pti"), fc)
        assert any("not connected" in t for _, t in fc.sent)

    def test_bad_code_rejected(self, client, db):
        u, _ = fleet_user(client, db, "tg3@example.com")
        db.add(DriverLinkCode(owner_user_id=u.id, code="GOOD2345")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 888, "/start WRONGCOD"), fc)
        assert db.execute(select(TelegramLink).where(TelegramLink.chat_id == 888)).first() is None
        assert any("invalid or expired" in t for _, t in fc.sent)

    def test_link_code_and_status_endpoints(self, client, db):
        u, h = fleet_user(client, db, "tg4@example.com")
        r = client.post("/api/fleet/telegram/link-code", headers=h, json={"driver_name": "Sam"})
        assert r.status_code == 200 and len(r.json()["code"]) == 8
        code = r.json()["code"]
        assert db.execute(select(DriverLinkCode).where(DriverLinkCode.code == code)).scalar_one().driver_name == "Sam"

        fc = FakeClient(); states: dict = {}; chat = 999
        tg.handle_update(db, states, _msg(1, chat, f"/start {code}"), fc)
        st = client.get("/api/fleet/telegram/status", headers=h).json()
        assert st["linked_count"] == 1

        # A saved inspection (as the web app would create) shows in the list.
        db.add(PreTripInspection(owner_user_id=u.id, unit_number="500", driver_name="Sam",
                                 inspection_type="pre", result="pass", defect_count=0, items=[]))
        db.commit()
        lst = client.get("/api/fleet/pti", headers=h).json()
        assert len(lst) == 1 and lst[0]["unit_number"] == "500" and lst[0]["inspection_type"] == "pre"

        link_id = st["drivers"][0]["id"]
        assert client.delete(f"/api/fleet/telegram/links/{link_id}", headers=h).status_code == 204
        assert client.get("/api/fleet/telegram/status", headers=h).json()["linked_count"] == 0

    def test_code_is_single_use_per_chat(self, client, db):
        u, _ = fleet_user(client, db, "tg5@example.com")
        db.add(DriverLinkCode(owner_user_id=u.id, code="ONCE2345")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 111, "/start ONCE2345"), fc)
        assert db.execute(select(TelegramLink).where(TelegramLink.chat_id == 111)).first() is not None
        tg.handle_update(db, states, _msg(2, 111, "/start ONCE2345"), fc)  # same chat re-taps: ok
        assert db.execute(select(TelegramLink).where(TelegramLink.chat_id == 111)).first() is not None
        tg.handle_update(db, states, _msg(3, 222, "/start ONCE2345"), fc)  # a different chat: rejected
        assert db.execute(select(TelegramLink).where(TelegramLink.chat_id == 222)).first() is None

    def test_unlink_revokes_the_code(self, client, db):
        u, h = fleet_user(client, db, "tg6@example.com")
        code = client.post("/api/fleet/telegram/link-code", headers=h, json={}).json()["code"]
        fc = FakeClient(); states: dict = {}; chat = 1212
        tg.handle_update(db, states, _msg(1, chat, f"/start {code}"), fc)
        link_id = client.get("/api/fleet/telegram/status", headers=h).json()["drivers"][0]["id"]
        assert client.delete(f"/api/fleet/telegram/links/{link_id}", headers=h).status_code == 204
        tg.handle_update(db, states, _msg(2, chat, f"/start {code}"), fc)  # revoked code
        assert client.get("/api/fleet/telegram/status", headers=h).json()["linked_count"] == 0

    def test_link_code_rejects_foreign_driver(self, client, db):
        _, h1 = fleet_user(client, db, "tg7a@example.com")
        u2, _ = fleet_user(client, db, "tg7b@example.com")
        drv = FleetDriver(owner_user_id=u2.id, name="Theirs")
        db.add(drv); db.commit()
        r = client.post("/api/fleet/telegram/link-code", headers=h1, json={"driver_id": str(drv.id)})
        assert r.status_code == 404

    def test_pti_private_mints_token_and_offers_webapp(self, client, db):
        u, _ = fleet_user(client, db, "tg8@example.com")
        db.add(TelegramLink(chat_id=707, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 707, "/pti"), fc)
        tok = db.execute(select(PtiToken).where(PtiToken.owner_user_id == u.id)).scalar_one()
        assert tok.chat_id == 707 and tok.used_at is None
        assert fc.webapps and f"t={tok.token}" in fc.webapps[0][1]  # link carries the token

    def test_pti_in_group_with_mention_sends_link(self, client, db):
        u, _ = fleet_user(client, db, "tg9@example.com")
        db.add(TelegramLink(chat_id=-100500, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, -100500, "/pti@yourfleet1_bot", chat_type="supergroup"), fc)
        tok = db.execute(select(PtiToken).where(PtiToken.owner_user_id == u.id)).scalar_one()
        # In a group the bot posts a plain URL link (not a web_app button).
        assert fc.links and f"t={tok.token}" in fc.links[0][1]
        assert not fc.webapps


def _cb(uid, chat_id, data):
    return {"update_id": uid, "callback_query": {
        "id": "cb1", "data": data, "from": {"first_name": "Rick"},
        "message": {"chat": {"id": chat_id, "type": "private"}}}}


def _loc_msg(uid, chat_id, lat, lng):
    return {"update_id": uid, "message": {"chat": {"id": chat_id, "type": "private"},
            "from": {"first_name": "Rick"}, "location": {"latitude": lat, "longitude": lng}}}


class TestServiceRequest:
    def test_full_flow_truck_matched(self, client, db, monkeypatch):
        from app.models import WorkOrder, WorkOrderServiceType
        from app.services import gemini
        monkeypatch.setattr(gemini, "is_configured", lambda: False)
        u, h = fleet_user(client, db, "req1@example.com")
        add_vehicle(client, h, unit="101")
        db.add(TelegramLink(chat_id=7001, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 7001, "/request"), fc)
        tg.handle_update(db, states, _msg(2, 7001, "truck 101, left steer losing air"), fc)
        assert any(d == "req:move:no" for _, d in fc.buttons)  # bot asked "can it move?"
        tg.handle_update(db, states, _cb(3, 7001, "req:move:no"), fc)  # not drivable
        tg.handle_update(db, states, _msg(4, 7001, "Fernley, NV"), fc)
        wo = db.execute(select(WorkOrder).where(WorkOrder.owner_user_id == u.id)).scalar_one()
        assert wo.vehicle_id is not None
        assert wo.service_type == WorkOrderServiceType.TOWING  # can't move -> towing
        assert wo.tg_chat_id == 7001 and wo.location_text == "Fernley, NV"
        assert "left steer" in wo.description
        assert any("Work order WO-" in t for _, t in fc.sent)
        assert states == {}  # conversation cleared

    def test_asks_which_truck_then_shared_pin(self, client, db, monkeypatch):
        from app.models import WorkOrder, WorkOrderServiceType
        from app.services import gemini
        monkeypatch.setattr(gemini, "is_configured", lambda: False)
        u, h = fleet_user(client, db, "req2@example.com")
        add_vehicle(client, h, unit="202")
        db.add(TelegramLink(chat_id=7002, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 7002, "/request"), fc)
        tg.handle_update(db, states, _msg(2, 7002, "air leak somewhere"), fc)  # no unit named
        assert any("Which truck" in t for _, t in fc.sent)
        tg.handle_update(db, states, _msg(3, 7002, "999"), fc)  # not in fleet
        assert any("couldn't find truck" in t for _, t in fc.sent)
        tg.handle_update(db, states, _msg(4, 7002, "202"), fc)  # correct unit
        assert any(d == "req:move:yes" for _, d in fc.buttons)
        tg.handle_update(db, states, _cb(5, 7002, "req:move:yes"), fc)  # drivable
        tg.handle_update(db, states, _loc_msg(6, 7002, 39.6, -119.2), fc)  # shared pin
        wo = db.execute(select(WorkOrder).where(WorkOrder.owner_user_id == u.id)).scalar_one()
        assert wo.service_type == WorkOrderServiceType.REPAIR  # drivable -> repair
        assert wo.location_lat == 39.6 and wo.location_lng == -119.2

    def test_cancel_clears_flow(self, client, db):
        u, _ = fleet_user(client, db, "req3@example.com")
        db.add(TelegramLink(chat_id=7003, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 7003, "/request"), fc)
        assert (7003, 0) in states
        tg.handle_update(db, states, _msg(2, 7003, "/cancel"), fc)
        assert (7003, 0) not in states

    def test_request_without_link_prompts_connect(self, client, db):
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 7004, "/request truck 1 is down"), fc)
        assert any("not connected" in t for _, t in fc.sent)

    def test_shop_assigned_posts_back(self, client, db, monkeypatch):
        # Assigning a shop to a Telegram-origin work order schedules a post-back
        # and the endpoint still succeeds (the send itself is best-effort).
        from app.models import Business, WorkOrder
        from app.services import gemini
        monkeypatch.setattr(gemini, "is_configured", lambda: False)
        u, h = fleet_user(client, db, "req5@example.com")
        add_vehicle(client, h, unit="303")
        db.add(TelegramLink(chat_id=7005, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 7005, "/request truck 303 brakes grinding"), fc)
        tg.handle_update(db, states, _cb(2, 7005, "req:move:yes"), fc)
        tg.handle_update(db, states, _msg(3, 7005, "Reno, NV"), fc)
        wo = db.execute(select(WorkOrder).where(WorkOrder.owner_user_id == u.id)).scalar_one()

        sent = {}
        from app.services import telegram as tgmod
        monkeypatch.setattr(tgmod, "notify_tg_shop_assigned",
                            lambda *a, **k: sent.setdefault("args", a))
        r = client.post(f"/api/fleet/work-orders/{wo.id}/assign-shop", headers=h,
                        json={"shop_name": "Santos Truck Repair"})
        assert r.status_code == 200
        # background task scheduled with this chat id and WO number
        assert sent["args"][0] == 7005 and sent["args"][1] == wo.wo_number

    def test_notify_without_token_is_safe(self):
        from app.services.telegram import notify_tg_shop_assigned
        notify_tg_shop_assigned(123, 5, "Santos Repair")  # no token -> no-op, no raise

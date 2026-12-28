"""Telegram bot: linking drivers and launching the Mini App. The inspection
itself runs in the web app (see test_tg_webapp)."""
import argparse
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app import cli
from app.db import SessionLocal
from app.models import (
    DriverLinkCode,
    FleetDriver,
    PreTripInspection,
    PtiToken,
    TelegramLink,
    Vehicle,
)
from app.services import telegram as tg
from sqlalchemy import select, text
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
    @pytest.fixture(autouse=True)
    def finalized(self, monkeypatch):
        """Stand in for finalize_pti: record what its thread was given and saw."""
        done = threading.Event()
        calls = []

        def fake_finalize(pti_id):
            with SessionLocal() as s:  # its own session, like the real one
                row = s.get(PreTripInspection, pti_id)
                calls.append({"id": pti_id, "video_path": row.video_path,
                              "thread": threading.current_thread()})
            done.set()

        monkeypatch.setattr("app.api.tg.finalize_pti", fake_finalize)
        return done, calls

    def test_handle_video_starts_finalize_thread_and_acks(
            self, client, db, monkeypatch, finalized):
        monkeypatch.setattr("app.services.gemini.is_configured", lambda: True)
        u, _ = fleet_user(client, db, "vid6@example.com")
        db.add(TelegramLink(chat_id=4006, owner_user_id=u.id, driver_name="Rick")); db.commit()
        pti = _awaiting_video_pti(db, u.id, 4006)
        fc = FakeClient(file_bytes=MP4_BYTES)
        tg.handle_update(db, {}, _video_msg(1, 4006), fc)

        done, calls = finalized
        assert done.wait(5), "finalize_pti was never started"
        assert len(calls) == 1 and calls[0]["id"] == pti.id
        assert calls[0]["video_path"].endswith(".mp4")  # clip committed before the thread
        worker = calls[0]["thread"]
        assert worker is not threading.main_thread() and worker.daemon
        # Only the ack: the verdict is finalize_pti's to post.
        assert len(fc.sent) == 1 and fc.sent[0][0] == 4006 and "Analyzing" in fc.sent[0][1]
        assert fc.links == []

    def test_failed_ack_still_starts_finalize(self, client, db, finalized):
        u, _ = fleet_user(client, db, "vid7@example.com")
        db.add(TelegramLink(chat_id=4007, owner_user_id=u.id, driver_name="Rick")); db.commit()
        pti = _awaiting_video_pti(db, u.id, 4007)

        class Blocked(FakeClient):
            def send_message(self, chat_id, text, buttons=None):
                raise httpx.ConnectError("bot was blocked")

        tg.handle_update(db, {}, _video_msg(1, 4007), Blocked(file_bytes=MP4_BYTES))
        done, calls = finalized
        assert done.wait(5) and calls[0]["id"] == pti.id

    def test_video_message_attaches_to_awaiting_inspection(self, client, db):
        u, _ = fleet_user(client, db, "vid1@example.com")
        db.add(TelegramLink(chat_id=4001, owner_user_id=u.id, driver_name="Rick")); db.commit()
        pti = _awaiting_video_pti(db, u.id, 4001)
        fc = FakeClient(file_bytes=MP4_BYTES); states: dict = {}
        tg.handle_update(db, states, _video_msg(1, 4001), fc)
        db.refresh(pti)
        assert pti.video_path and pti.video_path.endswith(".mp4")
        assert fc.downloaded == ["videos/clip_0.mp4"]
        assert fc.sent and fc.sent[0][0] == 4001  # acked in the chat it came from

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


# -------------------------------------------------- Task 7: AI shop-calling via TG
from tests.test_shop_calling import (  # noqa: E402
    _AllAnswer, _AllNoAnswer, _enable, _shop, _LAT, _LNG,
)
from app.models import BusinessCategory  # noqa: E402


def _wo_tg(db, owner_id, chat_id, status=None):
    from app.models import Vehicle, WorkOrder, WorkOrderServiceType, WorkOrderStatus
    v = Vehicle(owner_user_id=owner_id, unit_number="TG1")
    db.add(v); db.flush()
    wo = WorkOrder(owner_user_id=owner_id, wo_number=77, vehicle_id=v.id,
                   service_type=WorkOrderServiceType.REPAIR, description="left steer flat",
                   location_text="Dallas, TX", location_lat=_LAT, location_lng=_LNG,
                   status=status or WorkOrderStatus.LOOKING_FOR_SHOP, tg_chat_id=chat_id)
    db.add(wo); db.commit()
    return wo


class TestShopCallTelegram:
    def test_getquotes_callback_posts_shortlist(self, client, db, monkeypatch):
        from app.models import WorkOrderQuote
        from app.services.shop_calling import orchestrator
        _enable(monkeypatch)
        monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
        u, _ = fleet_user(client, db, "tgq1@example.com")
        db.add(TelegramLink(chat_id=8001, owner_user_id=u.id, driver_name="Rick")); db.commit()
        _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9001")
        _shop(db, "Mech B", 32.84, -96.80, BusinessCategory.MOBILE_MECHANIC, "(214) 555-9002")
        wo = _wo_tg(db, u.id, 8001)
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _cb(1, 8001, f"wo:getquotes:{wo.id}"), fc)
        accept_btns = [d for _, d in fc.buttons if d.startswith("wo:accept:")]
        assert len(accept_btns) == 2  # one book button per quote
        assert all(len(d.encode()) <= 64 for d in accept_btns)  # Telegram limit
        assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 2

    def test_accept_callback_commits(self, client, db, monkeypatch):
        from app.models import QuoteStatus, WorkOrderQuote, WorkOrderStatus
        from app.services.shop_calling import orchestrator
        _enable(monkeypatch)
        monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
        u, _ = fleet_user(client, db, "tgq2@example.com")
        db.add(TelegramLink(chat_id=8002, owner_user_id=u.id, driver_name="Rick")); db.commit()
        _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9101")
        wo = _wo_tg(db, u.id, 8002)
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _cb(1, 8002, f"wo:getquotes:{wo.id}"), fc)
        q = db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).first()
        assert q is not None
        tg.handle_update(db, states, _cb(2, 8002, f"wo:accept:{q.id}"), fc)
        db.refresh(wo); db.refresh(q)
        assert q.status == QuoteStatus.ACCEPTED
        assert wo.status == WorkOrderStatus.APPROVED
        assert wo.business_id == q.business_id
        assert any("WO-77" in t for _, t in fc.sent)  # booking confirmation

    def test_accept_rejects_foreign_chat(self, client, db, monkeypatch):
        from app.models import WorkOrderQuote, WorkOrderStatus
        from app.services.shop_calling import orchestrator
        _enable(monkeypatch)
        monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
        u, _ = fleet_user(client, db, "tgq6@example.com")
        db.add(TelegramLink(chat_id=8006, owner_user_id=u.id, driver_name="Rick")); db.commit()
        _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9601")
        wo = _wo_tg(db, u.id, 8006)
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _cb(1, 8006, f"wo:getquotes:{wo.id}"), fc)
        q = db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).first()
        # a different chat taps the accept button -> ignored
        tg.handle_update(db, states, _cb(2, 9999, f"wo:accept:{q.id}"), fc)
        db.refresh(wo)
        assert wo.status == WorkOrderStatus.QUOTE_RECEIVED  # untouched

    def test_getquotes_on_open_wo_transitions_to_quote_received(self, client, db, monkeypatch):
        # A Telegram-created WO starts OPEN; getquotes must move it through
        # looking_for_shop so the first quote lands it on quote_received.
        from app.models import WorkOrderQuote, WorkOrderStatus
        from app.services.shop_calling import orchestrator
        _enable(monkeypatch)
        monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
        u, _ = fleet_user(client, db, "tgq7@example.com")
        db.add(TelegramLink(chat_id=8007, owner_user_id=u.id, driver_name="Rick")); db.commit()
        _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9701")
        wo = _wo_tg(db, u.id, 8007, status=WorkOrderStatus.OPEN)
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _cb(1, 8007, f"wo:getquotes:{wo.id}"), fc)
        db.refresh(wo)
        assert wo.status == WorkOrderStatus.QUOTE_RECEIVED
        assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 1

    def test_getquotes_ignored_on_terminal_status(self, client, db, monkeypatch):
        from app.models import WorkOrderQuote, WorkOrderStatus
        from app.services.shop_calling import orchestrator
        _enable(monkeypatch)
        monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
        u, _ = fleet_user(client, db, "tgq8@example.com")
        db.add(TelegramLink(chat_id=8008, owner_user_id=u.id, driver_name="Rick")); db.commit()
        _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9801")
        wo = _wo_tg(db, u.id, 8008, status=WorkOrderStatus.APPROVED)
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _cb(1, 8008, f"wo:getquotes:{wo.id}"), fc)
        assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 0  # no dialing

    def test_action_rejected_when_chat_relinked_to_other_carrier(self, client, db, monkeypatch):
        # The chat that created the WO was later relinked to a different carrier;
        # it must no longer act on the first carrier's order.
        from app.models import WorkOrderQuote
        from app.services.shop_calling import orchestrator
        _enable(monkeypatch)
        monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
        u1, _ = fleet_user(client, db, "tgq9a@example.com")
        u2, _ = fleet_user(client, db, "tgq9b@example.com")
        _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9901")
        wo = _wo_tg(db, u1.id, 8009)  # owned by carrier 1
        db.add(TelegramLink(chat_id=8009, owner_user_id=u2.id, driver_name="Rick")); db.commit()  # now carrier 2
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _cb(1, 8009, f"wo:getquotes:{wo.id}"), fc)
        assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 0  # blocked

    def test_getquotes_no_answer_posts_numbers(self, client, db, monkeypatch):
        from app.services.shop_calling import orchestrator
        _enable(monkeypatch)
        monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllNoAnswer())
        u, _ = fleet_user(client, db, "tgq3@example.com")
        db.add(TelegramLink(chat_id=8003, owner_user_id=u.id, driver_name="Rick")); db.commit()
        _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9201")
        wo = _wo_tg(db, u.id, 8003)
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _cb(1, 8003, f"wo:getquotes:{wo.id}"), fc)
        assert any("(214) 555-9201" in t for _, t in fc.sent)  # manual-call number
        assert not any(d.startswith("wo:accept:") for _, d in fc.buttons)

    def test_finish_request_adds_button_when_enabled(self, client, db, monkeypatch):
        from app.services import gemini
        monkeypatch.setattr(gemini, "is_configured", lambda: False)
        _enable(monkeypatch)
        u, h = fleet_user(client, db, "tgq4@example.com")
        add_vehicle(client, h, unit="404")
        db.add(TelegramLink(chat_id=8004, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 8004, "/request truck 404 brakes grinding"), fc)
        tg.handle_update(db, states, _cb(2, 8004, "req:move:yes"), fc)
        tg.handle_update(db, states, _msg(3, 8004, "Reno, NV"), fc)
        assert any(d.startswith("wo:getquotes:") for _, d in fc.buttons)

    def test_finish_request_no_button_when_flag_off(self, client, db, monkeypatch):
        from app.services import gemini
        monkeypatch.setattr(gemini, "is_configured", lambda: False)
        u, h = fleet_user(client, db, "tgq5@example.com")  # flag stays off (default)
        add_vehicle(client, h, unit="505")
        db.add(TelegramLink(chat_id=8005, owner_user_id=u.id, driver_name="Rick")); db.commit()
        fc = FakeClient(); states: dict = {}
        tg.handle_update(db, states, _msg(1, 8005, "/request truck 505 brakes grinding"), fc)
        tg.handle_update(db, states, _cb(2, 8005, "req:move:yes"), fc)
        tg.handle_update(db, states, _msg(3, 8005, "Reno, NV"), fc)
        assert not any(d.startswith("wo:getquotes:") for _, d in fc.buttons)


class TestExpireStalePending:
    NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    def _pti(self, db, owner_id, age, mode="photo", result="pending",
             video_path=None, defect_count=0):
        pti = PreTripInspection(owner_user_id=owner_id, unit_number="104", driver_name="Rick",
                                inspection_type="pre", mode=mode, result=result,
                                video_path=video_path, defect_count=defect_count, items=[],
                                performed_at=self.NOW - age)
        db.add(pti); db.commit()
        return pti

    def test_expire_flips_old_awaiting_video(self, client, db):
        u, _ = fleet_user(client, db, "exp1@example.com")
        pti = self._pti(db, u.id, timedelta(hours=3, minutes=1), mode="video")
        db.expire_all()
        assert tg.expire_stale_pending(db, now=self.NOW) == 1
        db.refresh(pti)
        assert pti.result == "fail" and pti.defect_count == len(tg.PTI_ITEMS) > 0

    def test_expire_flips_stranded_pending(self, client, db):
        u, _ = fleet_user(client, db, "exp2@example.com")
        photo = self._pti(db, u.id, timedelta(minutes=61))
        # The clip arrived but the review never finished: the short threshold.
        clip = self._pti(db, u.id, timedelta(minutes=61), mode="video",
                         video_path="/media/pti/x/clip.mp4")
        db.expire_all()
        assert tg.expire_stale_pending(db, now=self.NOW) == 2
        db.refresh(photo); db.refresh(clip)
        assert photo.result == clip.result == "fail"
        assert photo.defect_count > 0 and clip.defect_count > 0

    def test_expire_leaves_fresh_and_terminal(self, client, db):
        u, _ = fleet_user(client, db, "exp3@example.com")
        fresh = self._pti(db, u.id, timedelta(minutes=59))
        passed = self._pti(db, u.id, timedelta(days=2), result="pass")
        failed = self._pti(db, u.id, timedelta(days=2), result="fail", defect_count=2)
        self._pti(db, u.id, timedelta(days=2))  # the only stale one
        db.expire_all()
        assert tg.expire_stale_pending(db, now=self.NOW) == 1
        for row in (fresh, passed, failed):
            db.refresh(row)
        assert (fresh.result, fresh.defect_count) == ("pending", 0)
        assert (passed.result, passed.defect_count) == ("pass", 0)
        assert (failed.result, failed.defect_count) == ("fail", 2)

    def test_expire_gives_awaiting_video_the_longer_threshold(self, client, db):
        u, _ = fleet_user(client, db, "exp4@example.com")
        pti = self._pti(db, u.id, timedelta(hours=2), mode="video")
        db.expire_all()
        assert tg.expire_stale_pending(db, now=self.NOW) == 0
        db.refresh(pti)
        assert pti.result == "pending"

    def test_expire_keeps_a_verdict_committed_while_it_runs(self, client, db):
        u, _ = fleet_user(client, db, "exp6@example.com")
        pti = self._pti(db, u.id, timedelta(days=2))
        swept = []

        def sweep():
            with SessionLocal() as s:
                swept.append(tg.expire_stale_pending(s, now=self.NOW))

        worker = threading.Thread(target=sweep, daemon=True)
        with SessionLocal() as writer:  # finalize, mid-commit: row locked, not yet visible
            row = writer.get(PreTripInspection, pti.id)
            row.result = "pass"
            writer.flush()
            worker.start()
            waiting = text("SELECT count(*) FROM pg_stat_activity WHERE "
                           "datname = current_database() AND wait_event_type = 'Lock'")
            deadline = time.monotonic() + 10
            with SessionLocal() as watcher:
                while not watcher.execute(waiting).scalar():
                    assert time.monotonic() < deadline, "sweep never reached the lock"
                    watcher.rollback()  # pg_stat_activity is cached per transaction
                    time.sleep(0.05)
            writer.commit()
        worker.join(10)
        assert swept == [0]
        db.refresh(pti)
        assert (pti.result, pti.defect_count) == ("pass", 0)

    def test_expire_defaults_to_the_current_time(self, client, db):
        u, _ = fleet_user(client, db, "exp5@example.com")
        self._pti(db, u.id, timedelta(0))  # NOW is long past by the real clock
        db.expire_all()
        assert tg.expire_stale_pending(db) == 1

    def test_bot_sweeps_before_first_poll_and_survives_a_sweep_error(
            self, monkeypatch, capsys):
        calls = []

        class StopLoop(BaseException):
            pass

        class Poller(FakeClient):
            def __init__(self, token):
                super().__init__()

            def set_menu_button(self, *a):
                pass

            def get_updates(self, offset, timeout=50):
                calls.append("poll")
                if calls.count("poll") == 2:
                    raise StopLoop
                return []

        def boom(db, now=None):
            calls.append("sweep")
            raise RuntimeError("db gone 123:secret")

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
        monkeypatch.setattr(tg, "TelegramClient", Poller)
        monkeypatch.setattr(tg, "expire_stale_pending", boom)
        with pytest.raises(StopLoop):
            cli.cmd_telegram_bot(argparse.Namespace(idle_interval=5))
        assert calls == ["sweep", "poll", "poll"]  # once per interval, not per poll
        out = capsys.readouterr().out
        assert "RuntimeError" in out and "123:secret" not in out

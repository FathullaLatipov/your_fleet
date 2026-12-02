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
from tests.test_fleet import fleet_user


class FakeClient:
    def __init__(self, file_bytes=b""):
        self.sent = []       # (chat_id, text)
        self.webapps = []    # (chat_id, url)
        self.links = []      # (chat_id, url) from send_link_button
        self.file_bytes = file_bytes
        self.downloaded = []  # file_paths requested via download_file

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

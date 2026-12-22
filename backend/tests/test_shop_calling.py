"""Phase 1 driver AI shop-calling: data model, discovery, mock engine,
ranking, orchestrator. Real call engine (RingCentral) is Phase 2."""


# ---------------------------------------------------------------- Task 1: model + config

def test_shop_call_settings_default_off():
    from app.config import Settings
    s = Settings()
    assert s.shop_call_enabled is False
    assert s.shop_call_engine == "mock"
    assert s.shop_call_max_shops == 5


def test_phase2_settings_defaults():
    from app.config import Settings
    s = Settings()
    assert s.voice_service_url == ""
    assert s.voice_service_token == ""
    assert s.shop_call_allowlist == ""
    assert s.shop_call_calling_hours == ""
    assert s.shop_call_max_call_s == 180
    assert s.shop_call_allowlist_set == set()


def test_allowlist_parses_and_normalizes():
    from app.config import Settings
    s = Settings(shop_call_allowlist="+1 650-555-0001, (650) 555 0002 , +16505550001")
    # spaces/dashes/parens stripped; leading + kept; duplicates collapse.
    assert s.shop_call_allowlist_set == {"+16505550001", "6505550002"}


def test_workordercall_table_and_quote_columns_exist():
    from app.models import Base, WorkOrderCall, WorkOrderCallStatus, WorkOrderQuote

    assert WorkOrderCallStatus.QUEUED.value == "queued"
    assert "work_order_calls" in Base.metadata.tables

    call_cols = set(WorkOrderCall.__table__.columns.keys())
    for c in ("id", "work_order_id", "business_id", "phone", "engine", "status",
              "started_at", "ended_at", "duration_s", "transcript", "outcome",
              "llm_usd", "tts_chars", "created_at"):
        assert c in call_cols, c

    quote_cols = set(WorkOrderQuote.__table__.columns.keys())
    for c in ("eta_minutes", "distance_mi", "work_order_call_id", "rank"):
        assert c in quote_cols, c


def test_phase2_columns_exist():
    """Phase 2 async path: itemized-quote breakdown, call recording/voice/lang/
    stt cost, and the Telegram message id used for the progressive shortlist."""
    from app.models import WorkOrder, WorkOrderCall, WorkOrderQuote

    assert "breakdown" in WorkOrderQuote.__table__.columns.keys()
    call_cols = set(WorkOrderCall.__table__.columns.keys())
    for c in ("recording_path", "voice", "language", "stt_usd"):
        assert c in call_cols, c
    assert "tg_quotes_msg_id" in WorkOrder.__table__.columns.keys()


# ---------------------------------------------------------------- Task 2: discovery

from types import SimpleNamespace  # noqa: E402

from app.models import Business, BusinessCategory, WorkOrderServiceType  # noqa: E402

# Dallas anchor; 1° latitude ≈ 69 miles.
_LAT, _LNG = 32.78, -96.80


def _shop(db, name, lat, lng, category, phone):
    b = Business(name=name, normalized_name=name.lower(), category=category,
                 lat=lat, lng=lng, phone=phone, is_published=True)
    db.add(b)
    db.commit()
    return b


def _wo(service_type=WorkOrderServiceType.REPAIR, lat=_LAT, lng=_LNG, text="Dallas, TX"):
    return SimpleNamespace(service_type=service_type, location_lat=lat,
                           location_lng=lng, location_text=text)


def test_find_candidate_shops_filters_by_service_and_phone(db):
    # A REPAIR request reaches tire shops (tire ∈ REPAIR's category set) but not a
    # pure towing shop; phoneless and far shops are excluded.
    from app.services.shop_calling.discovery import find_candidate_shops

    _shop(db, "Tire Near", 32.90, -96.80, BusinessCategory.TIRE, "(214) 555-0001")
    _shop(db, "Tire NoPhone", 32.85, -96.80, BusinessCategory.TIRE, None)
    _shop(db, "Towing Near", 32.88, -96.80, BusinessCategory.TOWING, "(214) 555-0002")
    _shop(db, "Tire Far", 35.78, -96.80, BusinessCategory.TIRE, "(214) 555-0003")  # ~207 mi

    shops = find_candidate_shops(db, _wo(WorkOrderServiceType.REPAIR), max_shops=5,
                                 radius_steps=(50,))
    names = [s.name for s in shops]
    assert names == ["Tire Near"]  # phoneless, wrong-service, and far ones excluded
    assert shops[0].phone and shops[0].distance_mi < 15


def test_find_candidate_shops_expands_radius_until_enough(db):
    from app.services.shop_calling.discovery import find_candidate_shops

    _shop(db, "Tire 70mi", 33.78, -96.80, BusinessCategory.TIRE, "(214) 555-0010")  # ~69 mi
    at50 = find_candidate_shops(db, _wo(WorkOrderServiceType.REPAIR), max_shops=1,
                                radius_steps=(50,))
    assert at50 == []
    expanded = find_candidate_shops(db, _wo(WorkOrderServiceType.REPAIR), max_shops=1,
                                    radius_steps=(50, 100))
    assert [s.name for s in expanded] == ["Tire 70mi"]


def test_ensure_location_geocodes_text_when_latlng_missing(db, monkeypatch):
    from app.services.shop_calling import discovery

    monkeypatch.setattr(discovery, "resolve_query",
                        lambda _db, _q: {"mode": "point", "lat": 40.0, "lng": -75.0})
    wo = _wo(lat=None, lng=None, text="Philadelphia, PA")
    assert discovery.ensure_location(db, wo) is True
    assert wo.location_lat == 40.0 and wo.location_lng == -75.0


def test_ensure_location_false_when_unresolvable(db, monkeypatch):
    from app.services.shop_calling import discovery

    monkeypatch.setattr(discovery, "resolve_query", lambda _db, _q: {"mode": "none"})
    wo = _wo(lat=None, lng=None, text="somewhere vague")
    assert discovery.ensure_location(db, wo) is False
    assert wo.location_lat is None


# ---------------------------------------------------------------- Task 3: voice engine


def _ctx(service_type=WorkOrderServiceType.TOWING, shop="Shop"):
    from app.services.shop_calling.engine import CallContext
    return CallContext(service_type=service_type, description="truck down, flat",
                       ai_analysis=None, language="en", city="Dallas", state="TX",
                       shop_name=shop)


def test_mock_engine_deterministic_under_seed():
    from app.services.shop_calling.engine import MockEngine
    o1 = MockEngine(seed=7).call_shop("+15551230001", _ctx())
    o2 = MockEngine(seed=7).call_shop("+15551230001", _ctx())
    assert (o1.answered, o1.price_cents, o1.eta_minutes) == \
           (o2.answered, o2.price_cents, o2.eta_minutes)


def test_mock_engine_price_in_service_range_when_answered():
    from app.services.shop_calling.engine import MockEngine
    e = MockEngine(seed=1)
    answered = 0
    for i in range(60):
        o = e.call_shop(f"+1555000{i:04d}", _ctx(WorkOrderServiceType.TOWING))
        if o.answered:
            answered += 1
            assert 50000 <= o.price_cents <= 120000  # $500–$1200
            assert 45 <= o.eta_minutes <= 90
            assert o.eta_text
        else:
            assert o.price_cents is None and o.eta_minutes is None
    assert answered > 0


def test_mock_engine_can_return_no_answer():
    from app.services.shop_calling.engine import MockEngine
    e = MockEngine(seed=3)
    outcomes = [e.call_shop(f"+1555111{i:04d}", _ctx()) for i in range(60)]
    assert any(not o.answered for o in outcomes)


def test_ringcentral_engine_not_implemented():
    import pytest
    from app.services.shop_calling.engine import RingCentralEngine
    with pytest.raises(NotImplementedError):
        RingCentralEngine().call_shop("+15550000000", _ctx())


def test_get_engine_defaults_to_mock():
    from app.services.shop_calling.engine import MockEngine, get_engine
    assert isinstance(get_engine(SimpleNamespace(shop_call_engine="mock")), MockEngine)


# ---------------------------------------------------------------- Task 4: ranking


def _q(price_cents=None, eta_minutes=None, distance_mi=None, name="q"):
    return SimpleNamespace(price_cents=price_cents, eta_minutes=eta_minutes,
                           distance_mi=distance_mi, name=name, rank=None)


def test_rank_cheaper_faster_closer_wins():
    from app.services.shop_calling.ranking import rank_quotes
    a = _q(10000, 60, 10, "A")
    b = _q(20000, 120, 20, "B")
    ranked = rank_quotes([b, a])
    assert [r.name for r in ranked] == ["A", "B"]
    assert a.rank == 1 and b.rank == 2


def test_rank_missing_price_sorts_below_complete():
    from app.services.shop_calling.ranking import rank_quotes
    full = _q(10000, 60, 10, "full")
    noprice = _q(None, 30, 5, "noprice")  # faster+closer but no price
    ranked = rank_quotes([noprice, full])
    assert ranked[0].name == "full" and ranked[0].rank == 1


def test_rank_caps_to_top():
    from app.services.shop_calling.ranking import rank_quotes
    items = [_q(10000 + i, 60, 10, f"q{i}") for i in range(6)]
    assert len(rank_quotes(items, top=3)) == 3


def test_rank_weights_shift_order():
    from app.services.shop_calling.ranking import rank_quotes
    pricey_fast = _q(100000, 30, 10, "fast")
    cheap_slow = _q(50000, 120, 10, "cheap")
    # price-weighted default → cheap wins
    assert rank_quotes([pricey_fast, cheap_slow])[0].name == "cheap"
    # eta-weighted → fast wins
    assert rank_quotes([pricey_fast, cheap_slow], w_price=0.1, w_eta=0.8, w_dist=0.1)[0].name == "fast"


# ---------------------------------------------------------------- Task 5: orchestrator

import uuid as _uuid  # noqa: E402


def _make_wo(db, service_type=WorkOrderServiceType.REPAIR, lat=_LAT, lng=_LNG,
             status=None, text="Dallas, TX"):
    from app.models import (User, UserRole, Vehicle, WorkOrder, WorkOrderStatus)
    u = User(email=f"wo-{_uuid.uuid4().hex[:8]}@ex.com", password_hash="x",
             full_name="Owner", role=UserRole.FLEET_MANAGER)
    db.add(u); db.flush()
    v = Vehicle(owner_user_id=u.id, unit_number="101")
    db.add(v); db.flush()
    wo = WorkOrder(owner_user_id=u.id, wo_number=1, vehicle_id=v.id,
                   service_type=service_type, description="left steer flat",
                   location_text=text, location_lat=lat, location_lng=lng,
                   status=status or WorkOrderStatus.LOOKING_FOR_SHOP)
    db.add(wo); db.commit()
    return wo


class _AllAnswer:
    def call_shop(self, phone, ctx):
        from app.services.shop_calling.engine import CallOutcome
        return CallOutcome(answered=True, price_cents=60000, eta_minutes=60,
                           eta_text="about 60 min", notes="ok",
                           transcript=[{"speaker": "shop", "text": "$600, 1h"}])


class _AllNoAnswer:
    def call_shop(self, phone, ctx):
        from app.services.shop_calling.engine import CallOutcome
        return CallOutcome(answered=False, notes="no answer")


def test_run_quote_calls_creates_quotes_and_moves_to_quote_received(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderQuote, WorkOrderStatus
    from app.services.shop_calling import orchestrator
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())

    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-1001")
    _shop(db, "Mech B", 32.84, -96.80, BusinessCategory.MOBILE_MECHANIC, "(214) 555-1002")
    wo = _make_wo(db)

    summary = orchestrator.run_quote_calls(db, wo.id)
    assert summary.answered == 2 and summary.quotes == 2 and summary.no_quotes is False
    db.refresh(wo)
    assert wo.status == WorkOrderStatus.QUOTE_RECEIVED
    quotes = db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).all()
    assert len(quotes) == 2
    assert all(q.rank in (1, 2) and q.distance_mi is not None and q.eta_minutes == 60
               for q in quotes)
    assert db.query(WorkOrderCall).filter_by(work_order_id=wo.id).count() == 2


def test_run_quote_calls_no_answers_stays_looking_and_lists_numbers(db, monkeypatch):
    from app.models import WorkOrderQuote, WorkOrderStatus
    from app.services.shop_calling import orchestrator
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllNoAnswer())

    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-2001")
    wo = _make_wo(db)
    summary = orchestrator.run_quote_calls(db, wo.id)
    assert summary.no_quotes is True
    assert any(c["phone"] == "(214) 555-2001" for c in summary.candidates_without_answer)
    db.refresh(wo)
    assert wo.status == WorkOrderStatus.LOOKING_FOR_SHOP
    assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 0


def test_run_quote_calls_is_idempotent(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderQuote
    from app.services.shop_calling import orchestrator
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-3001")
    wo = _make_wo(db)
    orchestrator.run_quote_calls(db, wo.id)
    orchestrator.run_quote_calls(db, wo.id)  # second run must not re-dial
    assert db.query(WorkOrderCall).filter_by(work_order_id=wo.id).count() == 1
    assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 1


def test_run_quote_calls_serializes_concurrent_dials_with_row_lock(db, monkeypatch):
    """Review Focus #6: two concurrent get-quotes on one order must not double-dial.
    run_quote_calls must take the work-order row lock (SELECT ... FOR UPDATE) as
    its FIRST step, before the idempotency check, so a run that starts while
    another holds the lock blocks *before* dialing — it must not sail past the
    unlocked read and call the engine a second time. Simulated with a second
    connection holding the row lock + a short lock_timeout; the discriminator is
    whether the engine was invoked at all (rows alone can't tell, since a later
    status UPDATE would conflict and roll back the dial either way)."""
    import pytest
    from sqlalchemy import text

    from app.db import SessionLocal
    from app.services.shop_calling import orchestrator
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-4001")
    wo = _make_wo(db)
    wo_id = wo.id

    # Spy: did execution reach shop discovery (i.e. get past the locking read)?
    reached = {"discovery": False}
    real_find = orchestrator.find_candidate_shops

    def _spy(*a, **k):
        reached["discovery"] = True
        return real_find(*a, **k)

    monkeypatch.setattr(orchestrator, "find_candidate_shops", _spy)
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())

    holder = SessionLocal()
    holder.execute(text("SELECT id FROM work_orders WHERE id = :i FOR UPDATE"),
                   {"i": str(wo_id)})  # request A holds the work-order row lock
    try:
        other = SessionLocal()
        other.execute(text("SET LOCAL lock_timeout = '400ms'"))
        with pytest.raises(Exception):  # blocked acquiring the lock -> times out
            orchestrator.run_quote_calls(other, wo_id)
        other.rollback(); other.close()
    finally:
        holder.rollback(); holder.close()

    # With the lock taken first, the blocked run never reaches discovery/dial.
    assert reached["discovery"] is False


def test_run_quote_calls_flags_unresolved_location(db, monkeypatch):
    from app.services.shop_calling import discovery, orchestrator
    monkeypatch.setattr(discovery, "resolve_query", lambda _db, _q: {"mode": "none"})
    engine_used = {"called": False}
    def _fail_engine(_s):
        engine_used["called"] = True
        return _AllAnswer()
    monkeypatch.setattr(orchestrator, "get_engine", _fail_engine)
    wo = _make_wo(db, lat=None, lng=None, text="vague place")
    summary = orchestrator.run_quote_calls(db, wo.id)
    assert summary.unresolved_location is True and summary.called == 0
    assert engine_used["called"] is False


# ------------------------------------------------- Phase 2: async dispatch (Task 3)

class _CaptureDispatch:
    """Stand-in for voice_client.dispatch_call — records jobs, never does HTTP."""
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def __call__(self, *, call_id, phone, context, callback_url, settings, sip=None):
        self.calls.append({"call_id": call_id, "phone": phone,
                           "context": context, "callback_url": callback_url, "sip": sip})
        if self.fail:
            from app.services.shop_calling.voice_client import VoiceDispatchError
            raise VoiceDispatchError("unreachable")


def test_dispatch_creates_queued_rows_and_posts_one_job_per_candidate(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderCallStatus
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-5001")
    _shop(db, "Mech B", 32.84, -96.80, BusinessCategory.MOBILE_MECHANIC, "(214) 555-5002")
    wo = _make_wo(db)

    summary = orchestrator.dispatch_quote_calls(
        db, wo.id, callback_base="https://api.example.com")
    assert summary.called == 2
    assert len(cap.calls) == 2
    rows = db.query(WorkOrderCall).filter_by(work_order_id=wo.id).all()
    assert len(rows) == 2
    assert {r.status for r in rows} == {WorkOrderCallStatus.QUEUED}
    assert {r.engine for r in rows} == {"ringcentral"}
    assert {c["call_id"] for c in cap.calls} == {str(r.id) for r in rows}
    assert all(c["callback_url"]
               == f"https://api.example.com/api/internal/shop-calls/{c['call_id']}/result"
               for c in cap.calls)


def test_dispatch_carries_owners_ringcentral_line(db, monkeypatch):
    import json as _json

    from app.models import Integration
    from app.services import crypto
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-5001")
    wo = _make_wo(db)
    creds = {"domain": "sip.ringcentral.com", "outbound_proxy": "sip20.ringcentral.com:5096",
             "username": "13475550226", "password": "pw", "authorization_id": "8025"}
    db.add(Integration(owner_user_id=wo.owner_user_id, provider="ringcentral",
                       status="connected",
                       token_encrypted=crypto.encrypt(_json.dumps({**creds, "device_id": "222"}))))
    db.commit()

    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    assert [c["sip"] for c in cap.calls] == [creds]


def test_dispatch_without_ringcentral_line_sends_no_sip(db, monkeypatch):
    from app.models import Integration
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-5001")
    wo = _make_wo(db)
    # a disconnected/errored row is not a line
    db.add(Integration(owner_user_id=wo.owner_user_id, provider="ringcentral", status="error"))
    db.commit()

    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    assert [c["sip"] for c in cap.calls] == [None]


def test_dispatch_context_includes_carrier_name_from_owner(db, monkeypatch):
    from app.models import User
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-5001")
    wo = _make_wo(db)
    owner = db.get(User, wo.owner_user_id)
    owner.carrier_name = "Acme Logistics"
    db.commit()
    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    assert cap.calls[0]["context"]["carrier_name"] == "Acme Logistics"


def test_dispatch_context_carrier_name_is_none_without_carrier_name_no_pii(db, monkeypatch):
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-5001")
    wo = _make_wo(db)  # owner has carrier_name=None, full_name="Owner"
    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    assert cap.calls[0]["context"]["carrier_name"] is None


def test_dispatch_context_carrier_name_is_capped_at_60(db, monkeypatch):
    from app.models import User
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-5001")
    wo = _make_wo(db)
    db.get(User, wo.owner_user_id).carrier_name = "X" * 200
    db.commit()
    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    assert cap.calls[0]["context"]["carrier_name"] == "X" * 60


def test_dispatch_skips_businesses_already_called(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderCallStatus
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    b = _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-6001")
    wo = _make_wo(db)
    db.add(WorkOrderCall(work_order_id=wo.id, business_id=b.id, phone=b.phone,
                         engine="ringcentral", status=WorkOrderCallStatus.COMPLETED))
    db.commit()

    summary = orchestrator.dispatch_quote_calls(
        db, wo.id, callback_base="https://api.example.com")
    assert summary.called == 0
    assert len(cap.calls) == 0


def test_dispatch_marks_failed_when_voice_service_unreachable(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderCallStatus
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch(fail=True)
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7001")
    wo = _make_wo(db)

    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    rows = db.query(WorkOrderCall).filter_by(work_order_id=wo.id).all()
    assert len(rows) == 1
    assert rows[0].status == WorkOrderCallStatus.FAILED


# ------------------------------------------- Phase 2: completion tracking (Task 6)

def test_outstanding_counts_only_queued_and_dialing(db):
    from app.models import WorkOrderCall, WorkOrderCallStatus as S
    from app.services.shop_calling import orchestrator
    wo = _make_wo(db)
    for st in (S.QUEUED, S.DIALING, S.COMPLETED, S.NO_ANSWER, S.FAILED, S.BUSY):
        db.add(WorkOrderCall(work_order_id=wo.id, engine="ringcentral", status=st))
    db.commit()
    assert orchestrator.outstanding_calls(db, wo.id) == 2


def test_last_settle_with_quotes_does_not_expand(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderCallStatus, WorkOrderQuote
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    b = _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-0001")
    wo = _make_wo(db)
    db.add(WorkOrderCall(work_order_id=wo.id, business_id=b.id, phone=b.phone,
                         engine="ringcentral", status=WorkOrderCallStatus.COMPLETED))
    db.add(WorkOrderQuote(work_order_id=wo.id, business_id=b.id, shop_name="Tire A",
                          price_cents=50000, eta_minutes=60))
    db.commit()
    orchestrator.on_call_settled(db, wo.id, callback_base="https://api.example.com")
    assert len(cap.calls) == 0  # batch done with a quote -> no expansion


def test_last_settle_zero_quotes_expands_once_to_new_businesses(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderCallStatus
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    called = _shop(db, "Called", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-0001")
    _shop(db, "Uncalled", 32.90, -96.80, BusinessCategory.TIRE, "(214) 555-0002")
    wo = _make_wo(db)
    db.add(WorkOrderCall(work_order_id=wo.id, business_id=called.id, phone=called.phone,
                         engine="ringcentral", status=WorkOrderCallStatus.NO_ANSWER))
    db.commit()
    orchestrator.on_call_settled(db, wo.id, callback_base="https://api.example.com")
    dialed = {c["phone"] for c in cap.calls}
    assert "(214) 555-0002" in dialed          # the uncalled shop gets dialed
    assert called.phone not in dialed          # the already-called one does not


def test_second_empty_completion_falls_back_to_manual_not_expand(db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderCallStatus, WorkOrderEvent
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    b = _shop(db, "Called", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-0001")
    wo = _make_wo(db)
    db.add(WorkOrderCall(work_order_id=wo.id, business_id=b.id, phone=b.phone,
                         engine="ringcentral", status=WorkOrderCallStatus.NO_ANSWER))
    # expansion already happened once (marker present)
    db.add(WorkOrderEvent(work_order_id=wo.id, actor_id=None,
                          note=orchestrator._EXPAND_MARKER))
    db.commit()
    orchestrator.on_call_settled(db, wo.id, callback_base="https://api.example.com")
    assert len(cap.calls) == 0
    events = db.query(WorkOrderEvent).filter_by(work_order_id=wo.id).all()
    assert any("Call manually" in (e.note or "") for e in events)


def test_on_call_settled_skips_expansion_when_order_not_looking(db, monkeypatch):
    """Defensive gate: don't dial (cost money, ring shops) for an order that has
    already left the shop-search stage (driver booked / approved / closed)."""
    from app.models import WorkOrderCall, WorkOrderCallStatus, WorkOrderStatus
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Uncalled", 32.90, -96.80, BusinessCategory.TIRE, "(214) 555-0002")
    called = _shop(db, "Called", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-0001")
    wo = _make_wo(db, status=WorkOrderStatus.APPROVED)
    db.add(WorkOrderCall(work_order_id=wo.id, business_id=called.id, phone=called.phone,
                         engine="ringcentral", status=WorkOrderCallStatus.NO_ANSWER))
    db.commit()
    orchestrator.on_call_settled(db, wo.id, callback_base="https://api.example.com")
    assert len(cap.calls) == 0


# ------------------------------------------- Phase 2: progressive Telegram (Task 7)

class _FakeTG:
    def __init__(self):
        self.sent = []
        self.edited = []
        self._next_id = 100

    def send_inline(self, chat_id, text, rows):
        self._next_id += 1
        self.sent.append({"chat_id": chat_id, "text": text, "rows": rows,
                          "mid": self._next_id})
        return self._next_id

    def edit_inline(self, chat_id, message_id, text, rows):
        self.edited.append({"chat_id": chat_id, "message_id": message_id,
                            "text": text, "rows": rows})

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append({"chat_id": chat_id, "text": text})


def _tg_wo_with_quote(db, chat_id=555, msg_id=None):
    from app.models import WorkOrderQuote
    wo = _make_wo(db)
    wo.tg_chat_id = chat_id
    wo.tg_quotes_msg_id = msg_id
    db.commit()
    q = WorkOrderQuote(work_order_id=wo.id, shop_name="Tire A", price_cents=50000,
                       eta_minutes=60, distance_mi=3.0, rank=1)
    db.add(q); db.commit()
    return wo, q


def test_first_quote_sends_and_stores_message_id(db):
    from app.services.telegram import notify_tg_quotes_ready
    wo, q = _tg_wo_with_quote(db, msg_id=None)
    fake = _FakeTG()
    notify_tg_quotes_ready(wo, [q], client=fake, db=db)
    assert len(fake.sent) == 1 and len(fake.edited) == 0
    db.refresh(wo)
    assert wo.tg_quotes_msg_id == fake.sent[0]["mid"]


def test_subsequent_quote_edits_same_message(db):
    from app.services.telegram import notify_tg_quotes_ready
    wo, q = _tg_wo_with_quote(db, msg_id=101)
    fake = _FakeTG()
    notify_tg_quotes_ready(wo, [q], client=fake, db=db)
    assert len(fake.edited) == 1 and len(fake.sent) == 0
    assert fake.edited[0]["message_id"] == 101


def test_notify_without_db_falls_back_to_send_only(db):
    from app.services.telegram import notify_tg_quotes_ready
    wo, q = _tg_wo_with_quote(db, msg_id=101)  # msg id set, but no db passed
    fake = _FakeTG()
    notify_tg_quotes_ready(wo, [q], client=fake)  # Phase-1 caller: no db
    assert len(fake.sent) == 1 and len(fake.edited) == 0


# ---------------------------------------------------------------- Task 6: web API

from tests.test_api import client, login, make_user  # noqa: E402,F401

BASE = "/api/fleet/work-orders"


def _fleet(client, db, email="shopcall@ex.com"):
    from app.models import UserRole
    u = make_user(db, email, role=UserRole.FLEET_MANAGER)
    return u, login(client, email)


def _wo_for(db, owner_id, service_type=WorkOrderServiceType.REPAIR, lat=_LAT, lng=_LNG,
            status=None, text="Dallas, TX", wo_number=1):
    from app.models import Vehicle, WorkOrder, WorkOrderStatus
    v = Vehicle(owner_user_id=owner_id, unit_number=f"U{wo_number}")
    db.add(v); db.flush()
    wo = WorkOrder(owner_user_id=owner_id, wo_number=wo_number, vehicle_id=v.id,
                   service_type=service_type, description="left steer flat",
                   location_text=text, location_lat=lat, location_lng=lng,
                   status=status or WorkOrderStatus.LOOKING_FOR_SHOP)
    db.add(wo); db.commit()
    return wo


def _enable(monkeypatch, **over):
    from app.config import get_settings
    s = get_settings()
    vals = {"shop_call_enabled": True, "shop_call_engine": "mock",
            "shop_call_max_shops": 5, **over}
    for k, v in vals.items():
        monkeypatch.setattr(s, k, v)


def test_get_quotes_disabled_returns_404(client, db):
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id)
    r = client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    assert r.status_code == 404


def test_get_quotes_requires_location(client, db, monkeypatch):
    from app.services.shop_calling import discovery
    _enable(monkeypatch)
    monkeypatch.setattr(discovery, "resolve_query", lambda _db, _q: {"mode": "none"})
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id, lat=None, lng=None, text="vague")
    r = client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    assert r.status_code == 422


def test_get_quotes_then_list_shortlist(client, db, monkeypatch):
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch)
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7001")
    _shop(db, "Mech B", 32.84, -96.80, BusinessCategory.MOBILE_MECHANIC, "(214) 555-7002")
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id)
    r = client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "quote_received"
    g = client.get(f"{BASE}/{wo.id}/quotes", headers=h)
    assert g.status_code == 200, g.text
    items = g.json()["quotes"]
    assert len(items) == 2
    assert all({"price_cents", "eta_minutes", "distance_mi", "rank"} <= set(q) for q in items)
    assert [q["rank"] for q in items] == sorted(q["rank"] for q in items)


def test_driver_accept_commits_to_approved(client, db, monkeypatch):
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch)
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-8001")
    _shop(db, "Mech B", 32.84, -96.80, BusinessCategory.MOBILE_MECHANIC, "(214) 555-8002")
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id)
    client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    quotes = client.get(f"{BASE}/{wo.id}/quotes", headers=h).json()["quotes"]
    chosen = quotes[0]["id"]
    r = client.post(f"{BASE}/{wo.id}/driver-accept/{chosen}", headers=h)
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["status"] == "approved"
    assert detail["accepted_quote_id"] == chosen
    statuses = {q["id"]: q["status"] for q in detail["quotes"]}
    assert statuses[chosen] == "accepted"
    assert all(v == "declined" for k, v in statuses.items() if k != chosen)


def test_driver_accept_rejects_foreign_quote(client, db, monkeypatch):
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch)
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-9001")
    u, h = _fleet(client, db)
    wo1 = _wo_for(db, u.id, wo_number=1)
    wo2 = _wo_for(db, u.id, wo_number=2)
    client.post(f"{BASE}/{wo2.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    foreign_qid = client.get(f"{BASE}/{wo2.id}/quotes", headers=h).json()["quotes"][0]["id"]
    r = client.post(f"{BASE}/{wo1.id}/driver-accept/{foreign_qid}", headers=h)
    assert r.status_code == 404


# ------------------------------------------- Phase 2: result callback (Task 4)

RESULT = "/api/internal/shop-calls"


def _auth(token="secret"):
    return {"Authorization": f"Bearer {token}"}


def _queued_call(db, wo, business=None, phone="+16505550001"):
    from app.models import WorkOrderCall, WorkOrderCallStatus
    c = WorkOrderCall(work_order_id=wo.id,
                      business_id=(business.id if business else None),
                      phone=phone, engine="ringcentral",
                      status=WorkOrderCallStatus.QUEUED)
    db.add(c); db.commit()
    return c


def test_result_writes_quote_and_moves_to_quote_received(client, db, monkeypatch):
    from app.models import (WorkOrderCall, WorkOrderCallStatus, WorkOrderQuote,
                            WorkOrderStatus)
    _enable(monkeypatch, voice_service_token="secret")
    u, _ = _fleet(client, db)
    b = _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-1001")
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo, business=b)
    r = client.post(f"{RESULT}/{call.id}/result", headers=_auth(), json={
        "outcome": "quoted", "total_cents": 54200, "eta_minutes": 90,
        "eta_text": "today 3pm",
        "breakdown": {"total_cents": 54200, "labor_cents": 9000, "tax_cents": 3200},
        "transcript": [{"speaker": "shop", "text": "542 total"}],
        "recording_path": "call-abc.wav", "voice": "rachel", "language": "en",
        "costs": {"llm_usd": 0.02, "tts_chars": 500, "stt_usd": 0.01},
    })
    assert r.status_code == 200, r.text
    db.refresh(wo)
    assert wo.status == WorkOrderStatus.QUOTE_RECEIVED
    q = db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).one()
    assert q.price_cents == 54200 and q.eta_minutes == 90 and q.rank == 1
    assert q.breakdown["labor_cents"] == 9000
    assert q.distance_mi is not None and q.shop_name == "Tire A"
    assert q.work_order_call_id == call.id
    db.refresh(call)  # observe the callback's commit (separate session)
    assert call.status == WorkOrderCallStatus.COMPLETED
    assert call.recording_path == "call-abc.wav" and call.stt_usd == 0.01
    assert call.voice == "rachel" and call.language == "en"


def test_result_rejects_bad_bearer(client, db, monkeypatch):
    _enable(monkeypatch, voice_service_token="secret")
    u, _ = _fleet(client, db)
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo)
    r = client.post(f"{RESULT}/{call.id}/result", headers=_auth("wrong"),
                    json={"outcome": "no_answer"})
    assert r.status_code == 401


def test_result_404_when_feature_disabled(client, db):
    # feature off (default) -> 404 even with a valid-looking token
    u, _ = _fleet(client, db)
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo)
    r = client.post(f"{RESULT}/{call.id}/result", headers=_auth(),
                    json={"outcome": "no_answer"})
    assert r.status_code == 404


def test_result_unknown_call_id_404(client, db, monkeypatch):
    import uuid as uu
    _enable(monkeypatch, voice_service_token="secret")
    r = client.post(f"{RESULT}/{uu.uuid4()}/result", headers=_auth(),
                    json={"outcome": "no_answer"})
    assert r.status_code == 404


def test_result_retry_on_terminal_call_is_noop(client, db, monkeypatch):
    from app.models import WorkOrderQuote
    _enable(monkeypatch, voice_service_token="secret")
    u, _ = _fleet(client, db)
    b = _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-1001")
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo, business=b)
    body = {"outcome": "quoted", "total_cents": 50000, "eta_minutes": 60}
    assert client.post(f"{RESULT}/{call.id}/result", headers=_auth(), json=body).status_code == 200
    # a retried callback for the now-terminal call must not insert a 2nd quote
    assert client.post(f"{RESULT}/{call.id}/result", headers=_auth(), json=body).status_code == 200
    assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 1


# ------------------------------------------- Phase 2: recording upload (Task 5)

def _wav_bytes():
    # Minimal RIFF/WAVE header + a little payload.
    return b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00" + b"\x00" * 24


def test_recording_upload_stores_and_sets_path(client, db, monkeypatch, tmp_path):
    from app.config import get_settings
    _enable(monkeypatch, voice_service_token="secret")
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    u, _ = _fleet(client, db)
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo)
    r = client.put(f"{RESULT}/{call.id}/recording", headers=_auth(),
                   files={"file": ("rec.wav", _wav_bytes(), "audio/wav")})
    assert r.status_code == 200, r.text
    db.refresh(call)
    assert call.recording_path
    assert (tmp_path / call.recording_path).is_file()


def test_recording_upload_bad_bearer(client, db, monkeypatch):
    _enable(monkeypatch, voice_service_token="secret")
    u, _ = _fleet(client, db)
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo)
    r = client.put(f"{RESULT}/{call.id}/recording", headers=_auth("nope"),
                   files={"file": ("rec.wav", _wav_bytes(), "audio/wav")})
    assert r.status_code == 401


def test_recording_upload_unknown_call_404(client, db, monkeypatch):
    import uuid as uu
    _enable(monkeypatch, voice_service_token="secret")
    r = client.put(f"{RESULT}/{uu.uuid4()}/recording", headers=_auth(),
                   files={"file": ("rec.wav", _wav_bytes(), "audio/wav")})
    assert r.status_code == 404


def test_recording_upload_rejects_non_audio(client, db, monkeypatch):
    _enable(monkeypatch, voice_service_token="secret")
    u, _ = _fleet(client, db)
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo)
    r = client.put(f"{RESULT}/{call.id}/recording", headers=_auth(),
                   files={"file": ("x.txt", b"not audio at all", "text/plain")})
    assert r.status_code == 422


def test_recording_upload_rejects_oversize(client, db, monkeypatch):
    from app.api import shop_calls_internal as sci
    _enable(monkeypatch, voice_service_token="secret")
    monkeypatch.setattr(sci, "MAX_CALL_RECORDING_BYTES", 8)  # tiny cap
    u, _ = _fleet(client, db)
    wo = _wo_for(db, u.id)
    call = _queued_call(db, wo)
    r = client.put(f"{RESULT}/{call.id}/recording", headers=_auth(),
                   files={"file": ("rec.wav", _wav_bytes(), "audio/wav")})
    assert r.status_code == 413


# ------------------------------------- Phase 2: engine routing + gate (Task 8)

def test_dialable_allowlist_and_hours():
    from datetime import datetime
    from types import SimpleNamespace
    from app.services.shop_calling import orchestrator
    # allowlist: only listed numbers dialable
    s = SimpleNamespace(shop_call_allowlist_set={"+16505550001"},
                        shop_call_calling_hours="")
    assert orchestrator._dialable("+1 650-555-0001", s) is True
    assert orchestrator._dialable("(214) 555-9999", s) is False
    # calling hours: inside window dialable, outside not
    s2 = SimpleNamespace(shop_call_allowlist_set=set(),
                         shop_call_calling_hours="08:00-18:00")
    assert orchestrator._dialable("+16505550001", s2, now=datetime(2026, 12, 22, 10, 0)) is True
    assert orchestrator._dialable("+16505550001", s2, now=datetime(2026, 12, 22, 3, 0)) is False


def test_get_quotes_ringcentral_dispatches_not_inline(client, db, monkeypatch):
    from app.models import WorkOrderCall, WorkOrderCallStatus, WorkOrderQuote
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch, shop_call_engine="ringcentral", voice_service_token="t",
            public_api_base="https://api.example.com")
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7101")
    _shop(db, "Mech B", 32.84, -96.80, BusinessCategory.MOBILE_MECHANIC, "(214) 555-7102")
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id)
    r = client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    assert r.status_code == 200, r.text
    assert len(cap.calls) == 2  # dispatched async
    rows = db.query(WorkOrderCall).filter_by(work_order_id=wo.id).all()
    assert {x.status for x in rows} == {WorkOrderCallStatus.QUEUED}
    assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 0  # not inline


def test_get_quotes_mock_still_runs_inline(client, db, monkeypatch):
    from app.models import WorkOrderQuote
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch)  # engine=mock
    monkeypatch.setattr(orchestrator, "get_engine", lambda s: _AllAnswer())
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7103")
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id)
    r = client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    assert r.status_code == 200, r.text
    assert db.query(WorkOrderQuote).filter_by(work_order_id=wo.id).count() == 1  # inline quote


def test_allowlist_blocks_non_listed_number(db, monkeypatch):
    from app.models import WorkOrderCall
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _enable(monkeypatch, shop_call_engine="ringcentral",
            shop_call_allowlist="+16505550000")
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7104")
    wo = _make_wo(db)
    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    assert len(cap.calls) == 0  # phone not in allowlist -> not dialed
    assert db.query(WorkOrderCall).filter_by(work_order_id=wo.id).count() == 0


def test_relap_while_batch_live_is_noop(client, db, monkeypatch):
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch, shop_call_engine="ringcentral", voice_service_token="t",
            public_api_base="https://api.example.com")
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7105")
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id)
    client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    n1 = len(cap.calls)
    assert n1 == 1
    # second tap while the batch is still in flight (QUEUED rows) -> no new dials
    client.post(f"{BASE}/{wo.id}/get-quotes", headers=h, json={"call_type": "roadside"})
    assert len(cap.calls) == n1


def test_tg_find_shops_ringcentral_dispatches(db, monkeypatch):
    from app.models import (TelegramLink, WorkOrderCall, WorkOrderCallStatus,
                            WorkOrderStatus)
    from app.services import telegram
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch, shop_call_engine="ringcentral",
            public_api_base="https://api.example.com")
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7106")
    wo = _make_wo(db, status=WorkOrderStatus.OPEN)
    wo.tg_chat_id = 9100
    db.commit()
    db.add(TelegramLink(chat_id=9100, owner_user_id=wo.owner_user_id, driver_name="R"))
    db.commit()
    fake = _FakeTG()
    telegram._cb_get_quotes(db, 9100, str(wo.id), fake)
    assert len(cap.calls) == 1  # dispatched async
    rows = db.query(WorkOrderCall).filter_by(work_order_id=wo.id).all()
    assert {r.status for r in rows} == {WorkOrderCallStatus.QUEUED}
    assert len(fake.sent) >= 1  # a "calling shops" note was posted


def test_get_quotes_ringcentral_fails_closed_without_public_api_base(client, db, monkeypatch):
    """Security: the result-callback URL must come from trusted config, never
    from the request Host header (spoofable -> token exfiltration). With no
    public_api_base set, the ringcentral path must fail closed and not dispatch."""
    from app.services.shop_calling import orchestrator
    _enable(monkeypatch, shop_call_engine="ringcentral", voice_service_token="t")
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7201")
    u, h = _fleet(client, db)
    wo = _wo_for(db, u.id)
    r = client.post(f"{BASE}/{wo.id}/get-quotes",
                    headers={**h, "Host": "evil.example.com"},
                    json={"call_type": "roadside"})
    assert r.status_code == 503
    assert len(cap.calls) == 0


# ---------------------- Final-review fixes (Important #1, #2, #3) ----------------

def test_dispatch_zero_dialed_runs_empty_path(db, monkeypatch):
    """Review #1: when the gate blocks every candidate (0 dispatched, 0 in
    flight), the empty-path must be REPORTED now — no silent stall."""
    from app.config import get_settings
    from app.models import WorkOrderEvent
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch()
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    s = get_settings()
    monkeypatch.setattr(s, "shop_call_allowlist", "+19999999999")  # matches nothing
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7301")
    wo = _make_wo(db)
    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    assert len(cap.calls) == 0
    events = db.query(WorkOrderEvent).filter_by(work_order_id=wo.id).all()
    assert any((e.note or "").startswith("AI calls reached no quotes") for e in events)


def test_dispatch_all_failed_runs_empty_path(db, monkeypatch):
    """Review #1: when every dispatch fails (rows FAILED, 0 in flight), the
    empty-path runs now rather than stalling with no callback ever arriving."""
    from app.models import WorkOrderEvent
    from app.services.shop_calling import orchestrator
    cap = _CaptureDispatch(fail=True)
    monkeypatch.setattr(orchestrator, "dispatch_call", cap)
    _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7302")
    wo = _make_wo(db)
    orchestrator.dispatch_quote_calls(db, wo.id, callback_base="https://api.example.com")
    events = db.query(WorkOrderEvent).filter_by(work_order_id=wo.id).all()
    assert any((e.note or "").startswith("AI calls reached no quotes") for e in events)


def test_quote_call_id_unique_prevents_double_insert(db):
    """Review #2 backstop: at most one quote per AI call. A duplicate/concurrent
    result callback that tries to insert a second quote for the same
    WorkOrderCall is rejected by the partial unique index."""
    import pytest
    from sqlalchemy.exc import IntegrityError
    from app.models import WorkOrderQuote
    b = _shop(db, "Tire A", 32.82, -96.80, BusinessCategory.TIRE, "(214) 555-7401")
    wo = _make_wo(db)
    call = _queued_call(db, wo, business=b)
    db.add(WorkOrderQuote(work_order_id=wo.id, shop_name="A", price_cents=1,
                          work_order_call_id=call.id))
    db.commit()
    db.add(WorkOrderQuote(work_order_id=wo.id, shop_name="B", price_cents=2,
                          work_order_call_id=call.id))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_calling_hours_default_now_uses_configured_tz(monkeypatch):
    """Review #3: the calling-hours window is evaluated in the configured
    timezone, not naive server/UTC time."""
    from datetime import datetime
    from types import SimpleNamespace
    from app.services.shop_calling import orchestrator
    captured = {}

    class _FakeDT:
        @staticmethod
        def now(tz=None):
            captured["tz"] = tz
            return datetime(2026, 12, 22, 10, 0, tzinfo=tz)  # 10:00 local in tz

    monkeypatch.setattr(orchestrator, "datetime", _FakeDT)
    s = SimpleNamespace(shop_call_allowlist_set=set(),
                        shop_call_calling_hours="08:00-18:00",
                        shop_call_timezone="America/Chicago")
    assert orchestrator._dialable("+16505550001", s) is True
    assert str(captured["tz"]) == "America/Chicago"

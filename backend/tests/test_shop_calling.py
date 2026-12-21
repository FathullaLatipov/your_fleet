"""Phase 1 driver AI shop-calling: data model, discovery, mock engine,
ranking, orchestrator. Real call engine (RingCentral) is Phase 2."""


# ---------------------------------------------------------------- Task 1: model + config

def test_shop_call_settings_default_off():
    from app.config import Settings
    s = Settings()
    assert s.shop_call_enabled is False
    assert s.shop_call_engine == "mock"
    assert s.shop_call_max_shops == 5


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

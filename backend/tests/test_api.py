"""API tests: auth, RBAC, search, offers, bookings, commissions, reviews."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.db as app_db
from app.main import app
from app.models import (
    Booking, BookingStatus, Business, BusinessCategory, Offer, OfferStatus,
    PartnerStatus, PlatformSetting, User, UserRole, utcnow,
)
from app.security import hash_password


@pytest.fixture
def client(db, engine, monkeypatch):
    # Route the app's sessions to the test database/session factory.
    from sqlalchemy.orm import sessionmaker

    from app.rate_limit import _hits
    _hits.clear()  # the in-memory limiter is keyed by IP and shared across tests
    TestSession = sessionmaker(bind=engine, expire_on_commit=False)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[app_db.get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


def make_business(db, name="Test Truck Repair", lat=32.78, lng=-96.80, **kw):
    b = Business(name=name, normalized_name=name.lower(),
                 category=BusinessCategory.TRUCK_TRAILER, lat=lat, lng=lng, **kw)
    db.add(b)
    db.commit()
    return b


def make_user(db, email, role=UserRole.DRIVER, password="password123"):
    from app.models import utcnow

    u = User(email=email, password_hash=hash_password(password),
             full_name="Test User", role=role, email_verified_at=utcnow())
    db.add(u)
    db.commit()
    return u


def login(client, email, password="password123"):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def approve(db, email):
    """Flip an API-registered account to APPROVED (registration lands PENDING)."""
    from app.models import UserApprovalStatus

    u = db.execute(select(User).where(User.email == email.lower())).scalar_one()
    u.approval_status = UserApprovalStatus.APPROVED
    db.commit()
    return u


class TestAuth:
    def test_register_login_me(self, client, db):
        r = client.post("/api/auth/register", json={
            "email": "d1@example.com", "password": "password123",
            "full_name": "Driver One", "role": "driver"})
        assert r.status_code == 201
        assert r.json()["approval_status"] == "pending"
        approve(db, "d1@example.com")
        h = login(client, "d1@example.com")
        assert client.get("/api/auth/me", headers=h).json()["email"] == "d1@example.com"

    def test_registration_is_pending_and_login_blocked(self, client, db):
        client.post("/api/auth/register", json={
            "email": "waiting@example.com", "password": "password123",
            "full_name": "Waiting", "role": "driver"})
        r = client.post("/api/auth/login",
                        json={"email": "waiting@example.com", "password": "password123"})
        assert r.status_code == 403
        assert "awaiting approval" in r.json()["detail"].lower()

    def test_cannot_register_admin(self, client):
        r = client.post("/api/auth/register", json={
            "email": "evil@example.com", "password": "password123",
            "full_name": "X", "role": "admin"})
        assert r.status_code == 422

    def test_wrong_password_rejected(self, client, db):
        make_user(db, "d2@example.com")
        r = client.post("/api/auth/login",
                        json={"email": "d2@example.com", "password": "wrongwrong"})
        assert r.status_code == 401

    def test_protected_route_requires_token(self, client):
        assert client.get("/api/auth/me").status_code == 401


class TestRBAC:
    def test_driver_cannot_access_admin(self, client, db):
        make_user(db, "d3@example.com")
        h = login(client, "d3@example.com")
        assert client.get("/api/admin/stats", headers=h).status_code == 403

    def test_admin_can_access_admin(self, client, db):
        make_user(db, "a1@example.com", role=UserRole.ADMIN)
        h = login(client, "a1@example.com")
        assert client.get("/api/admin/stats", headers=h).status_code == 200

    def test_non_owner_cannot_edit_business(self, client, db):
        b = make_business(db)
        make_user(db, "p1@example.com", role=UserRole.PROVIDER)
        h = login(client, "p1@example.com")
        r = client.patch(f"/api/businesses/{b.id}", headers=h, json={"description": "hi"})
        assert r.status_code == 403


class TestSearch:
    def test_distance_ordering(self, client, db):
        make_business(db, "Near Shop", lat=32.78, lng=-96.80)
        make_business(db, "Far Shop", lat=33.30, lng=-96.80)  # ~36 mi north
        r = client.get("/api/search", params={"lat": 32.78, "lng": -96.80,
                                              "radius_miles": 100})
        items = r.json()["items"]
        assert [i["name"] for i in items] == ["Near Shop", "Far Shop"]
        assert items[0]["distance_miles"] < items[1]["distance_miles"]

    def test_radius_excludes_far(self, client, db):
        make_business(db, "Near Shop", lat=32.78, lng=-96.80)
        make_business(db, "Far Shop", lat=35.00, lng=-96.80)
        r = client.get("/api/search", params={"lat": 32.78, "lng": -96.80,
                                              "radius_miles": 30})
        assert [i["name"] for i in r.json()["items"]] == ["Near Shop"]

    def test_unpublished_hidden(self, client, db):
        make_business(db, "Hidden Shop", is_published=False)
        r = client.get("/api/search", params={"q": "Hidden"})
        assert r.json()["total"] == 0

    def test_min_reviews_combines_yourfleet_and_google(self, client, db):
        make_business(db, "Few Reviews", google_rating=5.0, google_rating_count=3)
        make_business(db, "Many Reviews", google_rating=4.8, google_rating_count=900)
        r = client.get("/api/search", params={"min_reviews": 25, "sort": "rating"})
        assert [i["name"] for i in r.json()["items"]] == ["Many Reviews"]

    def test_partner_filter(self, client, db):
        make_business(db, "Partner Shop", partner_status=PartnerStatus.ACTIVE)
        make_business(db, "Plain Shop")
        r = client.get("/api/search", params={"partner_only": True})
        assert [i["name"] for i in r.json()["items"]] == ["Partner Shop"]


class TestOffers:
    def _provider_with_business(self, client, db):
        p = make_user(db, "prov@example.com", role=UserRole.PROVIDER)
        b = make_business(db, owner_user_id=p.id, partner_status=PartnerStatus.ACTIVE)
        return p, b, login(client, "prov@example.com")

    def test_offer_requires_price_below_standard(self, client, db):
        _, b, h = self._provider_with_business(client, db)
        r = client.post("/api/offers", headers=h, json={
            "business_id": str(b.id), "title": "Brake job special",
            "offer_type": "fixed_amount",
            "standard_price_cents": 100000, "marketplace_price_cents": 120000})
        assert r.status_code == 422

    def test_offer_lifecycle_and_public_visibility(self, client, db):
        _, b, h = self._provider_with_business(client, db)
        r = client.post("/api/offers", headers=h, json={
            "business_id": str(b.id), "title": "PM service deal",
            "offer_type": "fixed_amount",
            "standard_price_cents": 50000, "marketplace_price_cents": 40000})
        assert r.status_code == 201
        offer_id = r.json()["id"]
        # Not public before approval
        detail = client.get(f"/api/businesses/{b.id}").json()
        assert detail["offers"] == []
        # Admin approves
        make_user(db, "a2@example.com", role=UserRole.ADMIN)
        ha = login(client, "a2@example.com")
        assert client.post(f"/api/admin/offers/{offer_id}/decide", headers=ha,
                           json={"approve": True}).status_code == 200
        offers = client.get(f"/api/businesses/{b.id}").json()["offers"]
        assert len(offers) == 1 and offers[0]["savings_cents"] == 10000

    def test_approved_offer_hidden_if_not_partner(self, client, db):
        p = make_user(db, "prov2@example.com", role=UserRole.PROVIDER)
        b = make_business(db, "NonPartner", owner_user_id=p.id)  # partner_status=none
        o = Offer(business_id=b.id, title="X", offer_type="fixed_amount",
                  marketplace_price_cents=1000, status=OfferStatus.APPROVED,
                  created_by=p.id)
        db.add(o)
        db.commit()
        assert client.get(f"/api/businesses/{b.id}").json()["offers"] == []


class TestBookings:
    def _setup(self, client, db):
        driver = make_user(db, "drv@example.com")
        provider = make_user(db, "shop@example.com", role=UserRole.PROVIDER)
        b = make_business(db, owner_user_id=provider.id)
        hd = login(client, "drv@example.com")
        hp = login(client, "shop@example.com")
        r = client.post("/api/bookings", headers=hd, json={
            "business_id": str(b.id),
            "issue_description": "Engine losing power under load"})
        assert r.status_code == 201, r.text
        return r.json(), hd, hp

    def _move(self, client, headers, booking, to, **extra):
        return client.post(f"/api/bookings/{booking['id']}/transition", headers=headers,
                           json={"to_status": to, "version": booking["version"], **extra})

    def test_full_happy_path_with_commission(self, client, db):
        db.add(PlatformSetting(key="commission",
                               value={"model": "commission", "percent": 10.0}))
        db.commit()
        bk, hd, hp = self._setup(client, db)
        bk = self._move(client, hp, bk, "quoted", quoted_price_cents=150000).json()
        assert bk["status"] == "quoted" and bk["quoted_price_cents"] == 150000
        bk = self._move(client, hd, bk, "confirmed").json()
        bk = self._move(client, hp, bk, "in_progress").json()
        r = self._move(client, hp, bk, "completed", final_price_cents=160000)
        bk = r.json()
        assert bk["status"] == "completed"
        assert bk["commission_amount_cents"] == 16000
        assert bk["provider_payout_cents"] == 144000

    def test_driver_cannot_quote(self, client, db):
        bk, hd, _ = self._setup(client, db)
        r = self._move(client, hd, bk, "quoted", quoted_price_cents=100)
        assert r.status_code == 422

    def test_invalid_transition_rejected(self, client, db):
        bk, _, hp = self._setup(client, db)
        assert self._move(client, hp, bk, "completed", final_price_cents=1).status_code == 422

    def test_stale_version_conflict(self, client, db):
        bk, hd, hp = self._setup(client, db)
        assert self._move(client, hp, bk, "quoted", quoted_price_cents=100).status_code == 200
        # Driver acts on the stale (version 1) copy -> 409
        r = self._move(client, hd, bk, "cancelled")
        assert r.status_code == 409

    def test_outsider_cannot_see_booking(self, client, db):
        bk, _, _ = self._setup(client, db)
        make_user(db, "other@example.com")
        ho = login(client, "other@example.com")
        assert client.get(f"/api/bookings/{bk['id']}", headers=ho).status_code == 403

    def test_duplicate_submission_blocked(self, client, db):
        bk, hd, _ = self._setup(client, db)
        r = client.post("/api/bookings", headers=hd, json={
            "business_id": bk["business_id"],
            "issue_description": "Engine losing power under load"})
        assert r.status_code == 409

    def test_completion_requires_final_price(self, client, db):
        bk, hd, hp = self._setup(client, db)
        bk = self._move(client, hp, bk, "accepted").json()
        bk = self._move(client, hd, bk, "confirmed").json()
        bk = self._move(client, hp, bk, "in_progress").json()
        assert self._move(client, hp, bk, "completed").status_code == 422


class TestReviews:
    def _completed_booking(self, client, db):
        driver = make_user(db, "rev@example.com")
        provider = make_user(db, "revshop@example.com", role=UserRole.PROVIDER)
        b = make_business(db, owner_user_id=provider.id)
        booking = Booking(business_id=b.id, driver_id=driver.id,
                          issue_description="x" * 20, status=BookingStatus.COMPLETED,
                          final_price_cents=1000)
        db.add(booking)
        db.commit()
        return b, booking, login(client, "rev@example.com")

    def test_review_only_for_completed_booking(self, client, db):
        b, booking, h = self._completed_booking(client, db)
        r = client.post("/api/reviews", headers=h,
                        json={"booking_id": str(booking.id), "rating": 5, "text": "Great"})
        assert r.status_code == 201
        # Aggregate updated
        assert client.get(f"/api/businesses/{b.id}").json()["rating_avg"] == 5.0

    def test_duplicate_review_blocked(self, client, db):
        _, booking, h = self._completed_booking(client, db)
        payload = {"booking_id": str(booking.id), "rating": 4}
        assert client.post("/api/reviews", headers=h, json=payload).status_code == 201
        assert client.post("/api/reviews", headers=h, json=payload).status_code == 409

    def test_review_rejected_for_uncompleted(self, client, db):
        driver = make_user(db, "rev2@example.com")
        b = make_business(db)
        booking = Booking(business_id=b.id, driver_id=driver.id,
                          issue_description="x" * 20, status=BookingStatus.REQUESTED)
        db.add(booking)
        db.commit()
        h = login(client, "rev2@example.com")
        r = client.post("/api/reviews", headers=h,
                        json={"booking_id": str(booking.id), "rating": 5})
        assert r.status_code == 403

    def test_review_rejected_for_other_users_booking(self, client, db):
        _, booking, _ = self._completed_booking(client, db)
        make_user(db, "stranger@example.com")
        h = login(client, "stranger@example.com")
        r = client.post("/api/reviews", headers=h,
                        json={"booking_id": str(booking.id), "rating": 1})
        assert r.status_code == 403


class TestClaims:
    def test_claim_and_approval_flow(self, client, db):
        b = make_business(db)
        make_user(db, "claimer@example.com", role=UserRole.PROVIDER)
        h = login(client, "claimer@example.com")
        r = client.post("/api/claims", headers=h, json={
            "business_id": str(b.id),
            "evidence": "I am the owner; call the shop number to verify."})
        assert r.status_code == 201
        claim_id = r.json()["id"]
        make_user(db, "a3@example.com", role=UserRole.ADMIN)
        ha = login(client, "a3@example.com")
        r = client.post(f"/api/admin/claims/{claim_id}/decide", headers=ha,
                        json={"approve": True, "mark_identity_verified": True})
        assert r.status_code == 200
        db.expire_all()
        fresh = db.get(Business, b.id)
        assert fresh.owner_user_id is not None
        assert fresh.identity_verified_at is not None

    def test_cannot_claim_claimed_business(self, client, db):
        p = make_user(db, "owner@example.com", role=UserRole.PROVIDER)
        b = make_business(db, owner_user_id=p.id)
        make_user(db, "claimer2@example.com", role=UserRole.PROVIDER)
        h = login(client, "claimer2@example.com")
        r = client.post("/api/claims", headers=h, json={
            "business_id": str(b.id), "evidence": "Actually mine, trust me bro."})
        assert r.status_code == 409


class TestUniversalSearch:
    """One search box: city, 'City ST', state, ZIP, shop name, service term."""

    def test_city_without_comma_or_state(self, client, db):
        make_business(db, "Orlando Truck Fix", lat=28.5, lng=-81.4,
                      city="Orlando", state="FL")
        make_business(db, "Far Away Diesel", lat=47.6, lng=-122.3,
                      city="Seattle", state="WA")
        r = client.get("/api/search", params={"location": "Orlando"}).json()
        assert r["resolved_query"]["mode"] == "area"
        names = [i["name"] for i in r["items"]]
        assert "Orlando Truck Fix" in names and "Far Away Diesel" not in names
        r2 = client.get("/api/search", params={"location": "Orlando FL"}).json()
        assert r2["resolved_query"]["mode"] == "area"

    def test_state_name_and_code(self, client, db):
        make_business(db, "Sunshine Repair", lat=28.5, lng=-81.4,
                      city="Orlando", state="FL")
        make_business(db, "Lone Star Repair", lat=32.7, lng=-96.8,
                      city="Dallas", state="TX")
        for query in ("Florida", "FL"):
            r = client.get("/api/search", params={"location": query}).json()
            assert r["resolved_query"] == {"mode": "state", "label": "FL"}
            names = [i["name"] for i in r["items"]]
            assert "Sunshine Repair" in names and "Lone Star Repair" not in names

    def test_shop_name_fallback(self, client, db):
        make_business(db, "Santos Tires Unique", city="Orlando", state="FL")
        make_business(db, "Unrelated Towing", city="Dallas", state="TX")
        r = client.get("/api/search", params={"location": "Santos Tires Unique"}).json()
        assert r["resolved_query"]["mode"] == "text"
        assert r["total"] == 1
        assert r["items"][0]["name"] == "Santos Tires Unique"

    def test_category_keyword(self, client, db):
        from app.models import BusinessCategory
        tire = make_business(db, "Keyword Tire Place")
        tow = make_business(db, "Keyword Tow Place")
        tire.category = BusinessCategory.TIRE
        tow.category = BusinessCategory.TOWING
        db.commit()
        r = client.get("/api/search", params={"location": "towing"}).json()
        assert r["resolved_query"] == {"mode": "category", "label": "towing"}
        names = [i["name"] for i in r["items"]]
        assert "Keyword Tow Place" in names and "Keyword Tire Place" not in names

    def test_google_type_text_match(self, client, db):
        make_business(db, "Typed Shop", google_primary_type="Trailer repair shop")
        r = client.get("/api/search", params={"location": "Trailer repair shop"}).json()
        assert any(i["name"] == "Typed Shop" for i in r["items"])

    def test_street_address_geocoded_via_google(self, client, db, monkeypatch):
        # A full street address isn't in our city/ZIP dataset, so it falls back
        # to Google geocoding and then searches around the returned point.
        make_business(db, "Carlin Diesel", lat=40.70, lng=-116.10,
                      city="Carlin", state="NV")
        from app.services import google_places
        monkeypatch.setattr(google_places, "geocode_address",
                            lambda q, **k: (40.71, -116.11))
        r = client.get("/api/search",
                       params={"location": "2001 NV-766, Carlin, NV 89822"}).json()
        assert r["resolved_query"]["mode"] == "area"
        assert r["resolved_location"] is not None
        assert any(i["name"] == "Carlin Diesel" for i in r["items"])

    def test_biz_type_filters_dealers_and_truck_stops(self, client, db):
        make_business(db, "Big Rig Dealer", google_primary_type="Truck dealer")
        make_business(db, "City Car Dealer", google_primary_type="Car dealer")
        make_business(db, "TA Ashland", is_truck_stop=True,
                      amenities=["truck_parking", "shower", "scales"])
        make_business(db, "STM Tires #145", is_truck_stop=True,
                      amenities=["tire_change", "oil_change", "roadside"])
        make_business(db, "Just A Repair Shop", google_primary_type="Truck repair shop")

        r = client.get("/api/search", params={"biz_type": "dealership"}).json()
        names = {i["name"] for i in r["items"]}
        assert names == {"Big Rig Dealer", "City Car Dealer"}

        # Truck stops are the flagged, imported locations and carry their amenities.
        r2 = client.get("/api/search", params={"biz_type": "truck_stop"}).json()
        names2 = {i["name"] for i in r2["items"]}
        assert names2 == {"TA Ashland", "STM Tires #145"}
        ta = next(i for i in r2["items"] if i["name"] == "TA Ashland")
        assert ta["is_truck_stop"] is True
        assert ta["amenities"] == ["truck_parking", "shower", "scales"]

        # Truck stops also show under "All" (no facet) alongside ordinary shops.
        r_all = client.get("/api/search").json()
        assert {"TA Ashland", "STM Tires #145", "Just A Repair Shop"} <= {
            i["name"] for i in r_all["items"]
        }

        # An unknown value is rejected by the query validator (422), never silently
        # ignored.
        assert client.get("/api/search", params={"biz_type": "bogus"}).status_code == 422

    def test_raw_coordinates_resolve_to_exact_point(self, client, db, monkeypatch):
        # Pasting "lat, lng" should land on that exact spot — no geocoder call.
        from app.services import google_places

        def boom(*a, **k):
            raise AssertionError("coordinates should not be geocoded")

        monkeypatch.setattr(google_places, "geocode_address", boom)
        make_business(db, "Twin Cities Diesel", lat=44.84, lng=-93.01,
                      city="South St Paul", state="MN")
        r = client.get("/api/search",
                       params={"location": "44.843136, -93.013954"}).json()
        assert r["resolved_query"]["mode"] == "area"
        loc = r["resolved_location"]
        assert loc is not None
        assert abs(loc["lat"] - 44.843136) < 1e-4 and abs(loc["lng"] + 93.013954) < 1e-4
        assert any(i["name"] == "Twin Cities Diesel" for i in r["items"])

    def test_zip_is_not_mistaken_for_coordinates(self, db):
        # A 5-digit ZIP has one token, so it never parses as a lat/lng pair.
        from app.services.geo import _parse_latlng
        assert _parse_latlng("89408") is None
        assert _parse_latlng("44.84, -93.01") == (44.84, -93.01)
        assert _parse_latlng("44.84 -93.01") == (44.84, -93.01)
        # Out-of-US values are rejected (so they can fall through to geocoding).
        assert _parse_latlng("0, 0") is None

    def test_geocode_falls_back_to_osm(self, monkeypatch):
        # When Google is unavailable (no key / no billing), geocoding still works
        # via the free OpenStreetMap fallback.
        from app.services import google_places as g
        g._geocode_cache.clear()
        monkeypatch.setattr(g, "_geocode_via_geocoding_api", lambda *a: None)
        monkeypatch.setattr(g, "_geocode_via_places", lambda *a: None)
        monkeypatch.setattr(g, "_geocode_via_nominatim", lambda *a: (39.6, -119.2))
        assert g.geocode_address("1575 E Newlands Dr, Fernley, NV") == (39.6, -119.2)

    def test_geocode_strips_unit_and_retries(self, monkeypatch):
        # A messy street line ("Bldg C") fails strict geocoders; the simplified
        # variant without the unit must still resolve.
        from app.services import google_places as g
        g._geocode_cache.clear()

        def only_without_unit(addr, key, timeout):
            return (1.0, 2.0) if "bldg" not in addr.lower() else None

        monkeypatch.setattr(g, "_geocode_via_geocoding_api", lambda *a: None)
        monkeypatch.setattr(g, "_geocode_via_places", lambda *a: None)
        monkeypatch.setattr(g, "_geocode_via_nominatim", only_without_unit)
        assert g.geocode_address("1 Main St Bldg C, Town, NV 89408") == (1.0, 2.0)

    def test_shop_name_is_not_geocoded(self, client, db, monkeypatch):
        # A bare shop name must stay a free-text search, never a geocode call.
        from app.services import google_places

        def boom(*a, **k):
            raise AssertionError("a shop-name query should not be geocoded")

        monkeypatch.setattr(google_places, "geocode_address", boom)
        make_business(db, "Santos Tires Unique", city="Orlando", state="FL")
        r = client.get("/api/search",
                       params={"location": "Santos Tires Unique"}).json()
        assert r["resolved_query"]["mode"] == "text"
        assert r["items"][0]["name"] == "Santos Tires Unique"


class TestCarrierIdentity:
    def test_register_with_carrier_and_update(self, client, db):
        r = client.post("/api/auth/register", json={
            "email": "carrier-reg@example.com", "password": "secret123",
            "full_name": "Fathullaxon Latipov", "role": "fleet_manager",
            "carrier_name": "VKL TRUCKING INC", "mc_number": "123456",
            "dot_number": "7654321",
        })
        assert r.status_code == 201
        body = r.json()
        assert body["carrier_name"] == "VKL TRUCKING INC"
        assert body["mc_number"] == "123456" and body["dot_number"] == "7654321"
        approve(db, "carrier-reg@example.com")
        h = login(client, "carrier-reg@example.com", "secret123")
        me = client.get("/api/auth/me", headers=h).json()
        assert me["carrier_name"] == "VKL TRUCKING INC"
        # Profile update changes only what's sent; blanks clear a field
        r = client.patch("/api/me/profile", headers=h,
                         json={"mc_number": "999000", "dot_number": ""})
        updated = r.json()
        assert updated["mc_number"] == "999000"
        assert updated["dot_number"] is None
        assert updated["carrier_name"] == "VKL TRUCKING INC"


class TestTruckStopData:
    """The shipped truck-stop import file must stay valid for `seed-truck-stops`."""

    ALLOWED_AMENITIES = {
        "truck_parking", "overnight", "shower", "scales", "restaurant", "atm",
        "pet_area", "laundry", "maintenance", "roadside", "tire_change",
        "oil_change", "wifi", "pm_service", "roadside_service", "tire_service",
    }

    def _records(self):
        import json
        from pathlib import Path

        import app.cli as cli
        path = Path(cli.__file__).parent / "data" / "truck_stops.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def _loves_records(self):
        import json
        from pathlib import Path

        import app.cli as cli
        path = Path(cli.__file__).parent / "data" / "loves_stops.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_data_file_is_valid(self):
        recs = self._records()
        assert len(recs) > 600  # 365 TA/Petro + ~348 STM Tires
        cats = {c.value for c in BusinessCategory}
        for r in recs:
            assert r["name"] and isinstance(r["name"], str)
            assert r["category"] in cats
            assert r["state"] and len(r["state"]) == 2
            assert -90 <= r["lat"] <= 90 and -180 <= r["lng"] <= 180
            assert set(r["amenities"]) <= self.ALLOWED_AMENITIES

    def test_stm_tires_have_the_three_requested_amenities(self):
        stm = [r for r in self._records() if r["name"].startswith("STM Tires")]
        assert stm, "expected STM Tires locations in the feed"
        for r in stm:
            assert set(r["amenities"]) == {"tire_change", "oil_change", "roadside"}

    def test_loves_file_is_valid(self):
        recs = self._loves_records()
        assert len(recs) > 600  # ~623 travel stops + ~53 Speedco
        cats = {c.value for c in BusinessCategory}
        for r in recs:
            assert r["name"] and r["name"].startswith("Love's")
            assert r["category"] in cats
            assert r["state"] and len(r["state"]) == 2
            assert -90 <= r["lat"] <= 90 and -180 <= r["lng"] <= 180
            # every Love's/Speedco location carries exactly the three services
            assert set(r["amenities"]) == {"pm_service", "roadside_service", "tire_service"}

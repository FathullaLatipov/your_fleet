"""OEM dealer branches: loader upsert, "OEM parts" search facet, Google hours."""
from app.models import Business
from app.services.google_places import Candidate, enrich_businesses, hours_from_google
from app.services.oem_dealers import seed_oem_dealers
from sqlalchemy import select
from tests.test_api import client, make_business  # noqa: F401

DALLAS = {"group": "Rush Truck Centers", "brands": ["Peterbilt"],
          "name": "Rush Truck Centers - Dallas", "address": "515 N Loop 12",
          "city": "Irving", "state": "TX", "zip": "75061", "phone": "(972) 254-3211",
          "website": "https://www.rushtruckcenters.com/dallas",
          "hours": {"mon": [["07:00", "18:00"]]}, "lat": 32.8212, "lng": -96.9052}
DENVER = {"group": "MHC Kenworth", "brands": ["Kenworth"], "name": "MHC Kenworth - Denver",
          "city": "Denver", "state": "CO", "lat": 39.7801, "lng": -104.9012}


class TestSeed:
    def test_insert_then_rerun_updates_in_place(self, db):
        rep = seed_oem_dealers(db, [DALLAS, DENVER, {"name": "No coords", "group": "X"}])
        db.commit()
        assert (rep.added, rep.updated, rep.merged, rep.skipped) == (2, 0, 0, 1)
        b = db.execute(select(Business).where(Business.name == DALLAS["name"])).scalar_one()
        assert b.is_oem_dealer and b.oem_brands == ["Peterbilt"]
        assert b.dealer_group == "Rush Truck Centers" and b.is_published
        assert b.hours == {"mon": [["07:00", "18:00"]]} and b.phone_normalized == "9722543211"

        # Refreshed feed: new phone, an extra make. Same row, no duplicate.
        rep = seed_oem_dealers(db, [{**DALLAS, "phone": "(972) 000-1111",
                                     "brands": ["Peterbilt", "International"]}])
        db.commit()
        assert (rep.added, rep.updated) == (0, 1)
        rows = db.execute(select(Business).where(Business.is_oem_dealer)).scalars().all()
        assert len(rows) == 2
        db.refresh(b)
        assert b.phone == "(972) 000-1111" and b.oem_brands == ["International", "Peterbilt"]

    def test_existing_listing_is_flagged_not_duplicated(self, db):
        shop = make_business(db, name="Rush Truck Center Dallas", lat=32.8213, lng=-96.9051)
        shop.phone = "555-0100"
        db.commit()
        rep = seed_oem_dealers(db, [DALLAS])
        db.commit()
        assert (rep.added, rep.merged) == (0, 1)
        db.refresh(shop)
        assert shop.is_oem_dealer and shop.oem_brands == ["Peterbilt"]
        assert shop.name == "Rush Truck Center Dallas" and shop.phone == "555-0100"  # kept
        assert shop.website == DALLAS["website"]                                     # gap filled
        assert db.execute(select(Business)).scalars().all() == [shop]

    def test_unrelated_neighbour_is_left_alone(self, db):
        other = make_business(db, name="Joe's Tire Shop", lat=32.8213, lng=-96.9051)
        rep = seed_oem_dealers(db, [DALLAS])
        db.commit()
        assert rep.added == 1
        db.refresh(other)
        assert other.is_oem_dealer is False


class TestSearchFacet:
    def test_oem_facet_and_brand_filter(self, client, db):
        seed_oem_dealers(db, [DALLAS, DENVER])
        make_business(db, name="Plain Repair Shop", lat=32.82, lng=-96.90)
        db.commit()
        r = client.get("/api/search", params={"biz_type": "oem"}).json()
        assert r["total"] == 2
        item = next(i for i in r["items"] if i["name"] == DENVER["name"])
        assert item["is_oem_dealer"] is True and item["oem_brands"] == ["Kenworth"]
        assert item["dealer_group"] == "MHC Kenworth"

        r = client.get("/api/search", params={"biz_type": "oem", "oem_brand": "kenworth"}).json()
        assert [i["name"] for i in r["items"]] == [DENVER["name"]]
        # A make family: either make matches
        r = client.get("/api/search", params={"biz_type": "oem", "oem_brand": "Kenworth,Peterbilt"}).json()
        assert {i["name"] for i in r["items"]} == {DALLAS["name"], DENVER["name"]}
        r = client.get("/api/search", params={"biz_type": "oem", "oem_brand": "Volvo, Mack"}).json()
        assert r["total"] == 0
        # The map layer follows the same filter
        pts = client.get("/api/search/map", params={"biz_type": "oem"}).json()["items"]
        assert {p["name"] for p in pts} == {DALLAS["name"], DENVER["name"]}
        # Without the facet everything shows, dealers included
        assert client.get("/api/search").json()["total"] == 3
        assert client.get("/api/search", params={"biz_type": "nope"}).status_code == 422


class TestGoogleHours:
    def test_periods_convert(self):
        periods = [
            {"open": {"day": 1, "hour": 7, "minute": 0}, "close": {"day": 1, "hour": 17, "minute": 30}},
            {"open": {"day": 6, "hour": 22, "minute": 0}, "close": {"day": 0, "hour": 2, "minute": 0}},
        ]
        assert hours_from_google(periods) == {
            "mon": [["07:00", "17:30"]], "sat": [["22:00", "24:00"]], "sun": [["00:00", "02:00"]]}
        always = hours_from_google([{"open": {"day": 0, "hour": 0, "minute": 0}}])
        assert always["wed"] == [["00:00", "24:00"]] and len(always) == 7
        assert hours_from_google(None) is None and hours_from_google([]) is None

    def test_enrich_fills_hours_for_oem_only(self, db):
        seed_oem_dealers(db, [{**DENVER, "hours": None}])
        plain = make_business(db, name="Plain Repair Shop", lat=32.82, lng=-96.90)
        db.commit()
        hours = {"mon": [["06:00", "20:00"]]}
        calls = []

        def search(q, lat, lng):
            calls.append(q)
            return [Candidate(place_id="p1", name="MHC Kenworth - Denver", lat=lat, lng=lng,
                              rating=4.4, rating_count=310, maps_uri="https://maps.google.com/?cid=1",
                              hours=hours)]

        report = enrich_businesses(db, search, oem_only=True)
        assert report.processed == 1 and report.matched == 1 and len(calls) == 1
        dealer = db.execute(select(Business).where(Business.is_oem_dealer)).scalar_one()
        assert dealer.hours == hours and dealer.google_rating == 4.4
        db.refresh(plain)
        assert plain.google_synced_at is None


class TestShippedData:
    """The bundled app/data/oem_dealers.json must stay loadable as-is."""

    def test_records_are_well_formed(self):
        from app.services.oem_dealers import load_records

        records = load_records()
        assert len(records) > 1000
        days = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        for r in records:
            assert r["name"] and r["group"] and r["brands"], r
            assert 18 < r["lat"] < 72 and -171 < r["lng"] < -65, r["name"]
            assert len(r["state"]) == 2, r["name"]
            for day, spans in (r["hours"] or {}).items():
                assert day in days, r["name"]
                for start, end in spans:
                    assert "00:00" <= start < end <= "24:00", (r["name"], start, end)

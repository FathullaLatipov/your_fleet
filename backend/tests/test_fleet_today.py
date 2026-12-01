"""The /api/fleet/today operational board: tiles, decisions, spend, coming up."""
from tests.test_api import client  # noqa: F401
from tests.test_fleet import add_vehicle, fleet_user


class TestFleetToday:
    def test_shape_and_document_classification(self, client, db):
        u, h = fleet_user(client, db, "today1@example.com")
        add_vehicle(client, h, unit="T1")
        add_vehicle(client, h, unit="T2")

        r = client.get("/api/fleet/today", headers=h)
        assert r.status_code == 200
        d = r.json()

        assert d["fleet"]["trucks"] == 2
        t = d["tiles"]
        # Brand-new trucks have no papers on file -> each holds dispatch as "missing".
        assert t["docs_missing"] == 2
        assert t["docs_holding"] == t["docs_expired"] + t["docs_missing"]
        assert t["in_shop_now"] == 0

        # Each truck surfaces a "documents" decision row.
        docs = [n for n in d["needs_decision"] if n["category"] == "documents"]
        assert len(docs) == 2 and all(n["title"] == "Papers missing" for n in docs)

        for key in ("maintenance_cents", "fuel_cents", "total_cents", "label"):
            assert key in d["spend_month"]

    def test_empty_fleet_is_all_zero(self, client, db):
        _, h = fleet_user(client, db, "today2@example.com")
        r = client.get("/api/fleet/today", headers=h)
        assert r.status_code == 200
        d = r.json()
        assert d["fleet"]["trucks"] == 0
        assert d["needs_decision"] == [] and d["in_shop"] == []
        assert d["spend_month"]["total_cents"] == 0

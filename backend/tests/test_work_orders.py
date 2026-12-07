"""Work order flow: transitions, quotes, approval, closing, RBAC."""
from app.models import Business, UserRole, Vehicle, VehicleStatus
from tests.test_api import client, login, make_user  # noqa: F401
from tests.test_fleet import add_vehicle, fleet_user

BASE = "/api/fleet/work-orders"
PDF = b"%PDF-1.4 fake invoice bytes"
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 16


def make_wo(client, db, email, unit="WO1", service_type="repair"):
    owner, h = fleet_user(client, db, email)
    v = add_vehicle(client, h, unit=unit)
    r = client.post(BASE, headers=h, json={
        "vehicle_id": v["id"], "service_type": service_type,
        "priority": "urgent", "description": "Brakes grinding on the drive axle",
    })
    assert r.status_code == 201
    return owner, h, v, r.json()


def drive_to_closed(client, h, wo, amount=80000):
    """Run a work order from open to closed (invoice uploaded)."""
    wid = wo["id"]
    client.post(f"{BASE}/{wid}/send", headers=h, json={"call_type": "roadside"})
    qid = client.post(f"{BASE}/{wid}/quotes", headers=h,
                      json={"shop_name": "Santos Truck Repair", "price_cents": amount}
                      ).json()["quotes"][0]["id"]
    client.post(f"{BASE}/{wid}/quotes/{qid}/accept", headers=h)
    client.post(f"{BASE}/{wid}/approve", headers=h)
    client.post(f"{BASE}/{wid}/confirm", headers=h)
    client.post(f"{BASE}/{wid}/ready", headers=h)
    client.post(f"{BASE}/{wid}/attachments", headers=h, params={"kind": "invoice"},
                files={"file": ("invoice.pdf", PDF, "application/pdf")})
    r = client.post(f"{BASE}/{wid}/close", headers=h,
                    json={"final_amount_cents": amount, "discount_cents": 0,
                          "payment_method": "efs", "notes": "done"})
    assert r.status_code == 200
    return r.json()


class TestWorkOrderFlow:
    def test_full_happy_path(self, client, db):
        owner, h, v, wo = make_wo(client, db, "wo-flow@example.com")
        assert wo["status"] == "open" and wo["wo_number"] == 1

        # Send to shops (roadside call)
        r = client.post(f"{BASE}/{wo['id']}/send", headers=h,
                        json={"call_type": "roadside"})
        assert r.json()["status"] == "looking_for_shop"

        # Quote comes in
        r = client.post(f"{BASE}/{wo['id']}/quotes", headers=h, json={
            "shop_name": "Santos Truck Repair", "price_cents": 85000, "eta": "2 days",
        })
        assert r.status_code == 201
        wo2 = r.json()
        assert wo2["status"] == "quote_received" and wo2["quote_count"] == 1
        qid = wo2["quotes"][0]["id"]

        # Approve before accepting a quote is refused
        assert client.post(f"{BASE}/{wo['id']}/approve", headers=h).status_code == 409

        # Accept + approve
        r = client.post(f"{BASE}/{wo['id']}/quotes/{qid}/accept", headers=h)
        assert r.json()["accepted_quote_id"] == qid
        assert r.json()["shop_name"] == "Santos Truck Repair"
        r = client.post(f"{BASE}/{wo['id']}/approve", headers=h)
        assert r.json()["status"] == "approved"

        # Shop confirms -> in progress, truck goes in repair
        r = client.post(f"{BASE}/{wo['id']}/confirm", headers=h)
        assert r.json()["status"] == "in_progress"
        db.expire_all()
        assert db.get(Vehicle, v["id"]).status == VehicleStatus.IN_REPAIR

        # Update note, then ready
        assert client.post(f"{BASE}/{wo['id']}/notes", headers=h,
                           json={"note": "Shop says parts arrived"}).status_code == 201
        r = client.post(f"{BASE}/{wo['id']}/ready", headers=h)
        assert r.json()["status"] == "ready"

        # Closing without an invoice is refused
        close_body = {"final_amount_cents": 80000, "discount_cents": 5000,
                      "payment_method": "efs", "notes": "Paid via EFS check"}
        assert client.post(f"{BASE}/{wo['id']}/close", headers=h,
                           json=close_body).status_code == 409

        # Upload invoice (PDF) + payment proof, then close
        r = client.post(f"{BASE}/{wo['id']}/attachments", headers=h,
                        params={"kind": "invoice"},
                        files={"file": ("invoice.pdf", PDF, "application/pdf")})
        assert r.status_code == 201
        att_id = r.json()["id"]
        client.post(f"{BASE}/{wo['id']}/attachments", headers=h,
                    params={"kind": "payment_proof"},
                    files={"file": ("check.jpg", JPG, "image/jpeg")})
        r = client.post(f"{BASE}/{wo['id']}/close", headers=h, json=close_body)
        assert r.status_code == 200
        closed = r.json()
        assert closed["status"] == "closed"
        assert closed["final_amount_cents"] == 80000
        assert closed["payment_method"] == "efs"
        db.expire_all()
        assert db.get(Vehicle, v["id"]).status == VehicleStatus.ACTIVE

        # The repair landed on the service records ledger
        recs = client.get("/api/fleet/service-records", headers=h).json()
        assert any("WO-1" in rec["description"] for rec in recs)

        # Attachment downloads back with auth
        r = client.get(f"{BASE}/{wo['id']}/attachments/{att_id}", headers=h)
        assert r.status_code == 200 and r.content == PDF

    def test_closed_cost_keeps_chosen_service_type(self, client, db):
        # A non-repair work order must not be logged as "Repair" on the ledger.
        _, h, _, wo = make_wo(client, db, "wo-type@example.com", service_type="roadside")
        drive_to_closed(client, h, wo)
        recs = client.get("/api/fleet/service-records", headers=h).json()
        rec = next(r for r in recs if "WO-" in (r["description"] or ""))
        assert rec["service_type"] == "roadside"
        assert rec["type_label"] == "Roadside service"

    def test_transitions_enforced(self, client, db):
        _, h, _, wo = make_wo(client, db, "wo-trans@example.com")
        assert client.post(f"{BASE}/{wo['id']}/ready", headers=h).status_code == 409
        assert client.post(f"{BASE}/{wo['id']}/confirm", headers=h).status_code == 409
        # Quotes only after the request was sent
        assert client.post(f"{BASE}/{wo['id']}/quotes", headers=h,
                           json={"shop_name": "Early Shop"}).status_code == 409

    def test_reject_returns_to_search(self, client, db):
        _, h, _, wo = make_wo(client, db, "wo-reject@example.com")
        client.post(f"{BASE}/{wo['id']}/send", headers=h, json={"call_type": "scheduled"})
        r = client.post(f"{BASE}/{wo['id']}/quotes", headers=h,
                        json={"shop_name": "Pricey Shop", "price_cents": 300000})
        qid = r.json()["quotes"][0]["id"]
        client.post(f"{BASE}/{wo['id']}/quotes/{qid}/accept", headers=h)
        r = client.post(f"{BASE}/{wo['id']}/reject", headers=h,
                        json={"note": "Too expensive"})
        body = r.json()
        assert body["status"] == "looking_for_shop"
        assert body["accepted_quote_id"] is None
        assert body["quotes"][0]["status"] == "declined"

    def test_assign_shop_from_directory(self, client, db):
        _, h, _, wo = make_wo(client, db, "wo-assign@example.com")
        biz = Business(name="Map Picked Truck Repair",
                       normalized_name="map picked truck repair",
                       lat=41.6, lng=-93.6, city="Des Moines", state="IA")
        db.add(biz)
        db.commit()
        # Directly from open: assigns the shop and moves to looking_for_shop
        r = client.post(f"{BASE}/{wo['id']}/assign-shop", headers=h,
                        json={"business_id": str(biz.id)})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "looking_for_shop"
        assert body["shop_name"] == "Map Picked Truck Repair"
        assert body["business_id"] == str(biz.id)
        assert body["call_type"] == "scheduled"
        # Re-assign by free-text name while still looking
        r = client.post(f"{BASE}/{wo['id']}/assign-shop", headers=h,
                        json={"shop_name": "Backup Shop LLC"})
        assert r.json()["shop_name"] == "Backup Shop LLC"
        assert r.json()["business_id"] is None
        # Neither id nor name is rejected
        assert client.post(f"{BASE}/{wo['id']}/assign-shop", headers=h,
                           json={}).status_code == 422

    def test_truck_brings_its_driver_and_trailer(self, client, db):
        _, h = fleet_user(client, db, "wo-link@example.com")
        v = add_vehicle(client, h, unit="L43")
        d = client.post("/api/fleet/drivers", headers=h, json={"name": "Mannie Brown"}).json()
        client.patch(f"/api/fleet/drivers/{d['id']}", headers=h,
                     json={"assigned_vehicle_id": v["id"]})
        t = client.post("/api/fleet/trailers", headers=h, json={"unit_number": "T-43"}).json()
        client.patch(f"/api/fleet/trailers/{t['id']}", headers=h,
                     json={"assigned_vehicle_id": v["id"]})

        # Only the truck given -> driver and trailer come along
        wo = client.post(BASE, headers=h, json={
            "vehicle_id": v["id"], "description": "Air leak at the gladhands"}).json()
        assert wo["driver_id"] == d["id"] and wo["driver_name"] == "Mannie Brown"
        assert wo["trailer_id"] == t["id"] and wo["trailer_unit"] == "T-43"

        # Explicit nulls (console form "— none —") are respected
        wo2 = client.post(BASE, headers=h, json={
            "vehicle_id": v["id"], "driver_id": None, "trailer_id": None,
            "description": "Truck-only PM service"}).json()
        assert wo2["driver_id"] is None and wo2["trailer_id"] is None

    def test_pasted_png_invoice_and_delete(self, client, db):
        _, h, _, wo = make_wo(client, db, "wo-paste@example.com")
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32  # what a clipboard screenshot uploads
        r = client.post(f"{BASE}/{wo['id']}/attachments", headers=h,
                        params={"kind": "invoice"},
                        files={"file": ("invoice-pasted.png", png, "image/png")})
        assert r.status_code == 201
        att = r.json()
        assert att["content_type"] == "image/png"
        # Wrong paste -> remove it
        r = client.delete(f"{BASE}/{wo['id']}/attachments/{att['id']}", headers=h)
        assert r.status_code == 204
        detail = client.get(f"{BASE}/{wo['id']}", headers=h).json()
        assert detail["attachments"] == []
        assert any("Invoice removed" in (e["note"] or "") for e in detail["events"])

    def test_create_requires_unit(self, client, db):
        _, h = fleet_user(client, db, "wo-unit@example.com")
        r = client.post(BASE, headers=h, json={"description": "No unit picked here"})
        assert r.status_code == 422

    def test_photo_must_be_image(self, client, db):
        _, h, _, wo = make_wo(client, db, "wo-photo@example.com")
        r = client.post(f"{BASE}/{wo['id']}/attachments", headers=h,
                        params={"kind": "photo"},
                        files={"file": ("x.pdf", PDF, "application/pdf")})
        assert r.status_code == 422

    def test_rbac(self, client, db):
        _, h, _, wo = make_wo(client, db, "wo-rbac@example.com")
        make_user(db, "wo-prov@example.com", role=UserRole.PROVIDER)
        hp = login(client, "wo-prov@example.com")
        assert client.get(BASE, headers=hp).status_code == 403
        _, h2 = fleet_user(client, db, "wo-other@example.com")
        assert client.get(f"{BASE}/{wo['id']}", headers=h2).status_code == 404


class TestWorkOrderLocationAndAI:
    def test_location_is_geocoded_on_create(self, client, db):
        # A known city resolves to a point via the shop-search resolver; an
        # out-of-dataset string is still kept as text with no coordinates.
        from app.models import Business

        db.add(Business(name="Reno Diesel", normalized_name="reno diesel",
                        city="Reno", state="NV", lat=39.53, lng=-119.81,
                        is_published=True))
        db.commit()
        _, h = fleet_user(client, db, "wo-loc@example.com")
        v = add_vehicle(client, h, unit="LOC1")
        r = client.post(BASE, headers=h, json={
            "vehicle_id": v["id"], "description": "Coolant leak at the water pump",
            "location": "Reno, NV",
        })
        assert r.status_code == 201
        wo = r.json()
        assert wo["location_text"] == "Reno, NV"
        assert wo["location_lat"] is not None and wo["location_lng"] is not None

    def test_ai_analysis_is_stored_normalized(self, client, db):
        _, h = fleet_user(client, db, "wo-ai@example.com")
        v = add_vehicle(client, h, unit="AI1")
        r = client.post(BASE, headers=h, json={
            "vehicle_id": v["id"], "description": "Transmission not going into gear",
            "ai_analysis": {
                "summary": "Transmission won't shift",
                "system": "Transmission", "urgency": "high",
                "recommended_service_type": "repair",
                "questions_for_shop": ["Fluid level?", "Any codes?", "x", "y", "z extra"],
                "junk_key": "dropped",
            },
        })
        assert r.status_code == 201
        ai = r.json()["ai_analysis"]
        assert ai["system"] == "Transmission" and ai["urgency"] == "high"
        assert "junk_key" not in ai
        assert len(ai["questions_for_shop"]) == 4  # capped

    def test_ai_triage_endpoint(self, client, db, monkeypatch):
        from app.services import gemini

        monkeypatch.setattr(gemini, "is_configured", lambda: True)
        monkeypatch.setattr(gemini, "analyze_description", lambda d: {
            "summary": "Brake issue", "system": "Brakes", "component": None,
            "likely_cause": None, "urgency": "high",
            "recommended_service_type": "repair", "questions_for_shop": ["Which axle?"],
        })
        _, h = fleet_user(client, db, "wo-triage@example.com")
        r = client.post(f"{BASE}/ai-triage", headers=h,
                        json={"description": "brakes grinding hard"})
        assert r.status_code == 200
        body = r.json()
        assert body["configured"] is True
        assert body["analysis"]["system"] == "Brakes"

    def test_ai_triage_reports_unconfigured(self, client, db, monkeypatch):
        from app.services import gemini

        monkeypatch.setattr(gemini, "is_configured", lambda: False)
        _, h = fleet_user(client, db, "wo-triage2@example.com")
        r = client.post(f"{BASE}/ai-triage", headers=h,
                        json={"description": "brakes grinding hard"})
        assert r.status_code == 200
        assert r.json() == {"configured": False, "analysis": None}

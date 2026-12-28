"""Reports: catalog, JSON preview, XLSX/PDF downloads, filters, RBAC."""
import io

from app.models import ExpenseCategory, UserRole, VehicleExpense, utcnow
from tests.test_api import client, login, make_user  # noqa: F401
from tests.test_fleet import add_vehicle, fleet_user
from tests.test_fleet_finance import LOAN

BASE = "/api/fleet/reports"


def seed(client, db, email):
    owner, h = fleet_user(client, db, email)
    v = add_vehicle(client, h, unit="R1")
    client.put(f"/api/fleet/vehicles/{v['id']}/loan", headers=h, json=LOAN)
    db.add(VehicleExpense(vehicle_id=v["id"], category=ExpenseCategory.TIRES,
                          description="Steer tires (2)", amount_cents=118000,
                          created_by=owner.id, incurred_at=utcnow()))
    db.commit()
    return h, v


class TestReports:
    def test_catalog(self, client, db):
        h, v = seed(client, db, "rep1@example.com")
        r = client.get(BASE, headers=h).json()
        keys = {x["key"] for x in r["reports"]}
        assert {"loan", "maint", "cost", "compliance", "drivers", "workorders"} <= keys
        truck = next(t for t in r["trucks"] if t["vehicle_id"] == v["id"])
        assert truck["financed"] is True

    def test_json_preview_and_files(self, client, db):
        h, v = seed(client, db, "rep2@example.com")
        # JSON preview of the loan report
        r = client.get(f"{BASE}/loan", headers=h, params={"vehicle_id": v["id"]})
        assert r.status_code == 200
        rep = r.json()
        assert "Truck #R1" in rep["title"]
        assert len(rep["sections"]) == 2  # overview + schedule
        assert len(rep["sections"][1]["rows"]) == LOAN["term_months"]
        # XLSX parses and contains the data
        r = client.get(f"{BASE}/maint", headers=h, params={"format": "xlsx", "period": "all"})
        assert r.status_code == 200 and r.content[:2] == b"PK"
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        text = "\n".join(str(c.value) for ws in wb.worksheets
                         for row in ws.iter_rows() for c in row if c.value)
        assert "Steer tires (2)" in text
        # PDF magic
        r = client.get(f"{BASE}/cost", headers=h, params={"format": "pdf"})
        assert r.status_code == 200 and r.content[:5] == b"%PDF-"
        assert 'filename="YourFleet' in r.headers["content-disposition"]

    def test_workorders_report_by_service_type(self, client, db):
        from app.models import WorkOrder, WorkOrderStatus

        h, v = seed(client, db, "rep-wo@example.com")
        for stype, cents in (("towing", 65000), ("truck_wash", 9000), ("towing", 40000)):
            wo = client.post("/api/fleet/work-orders", headers=h, json={
                "vehicle_id": v["id"], "service_type": stype, "priority": "urgent",
                "description": f"{stype} job"}).json()
            row = db.get(WorkOrder, wo["id"])
            row.status = WorkOrderStatus.CLOSED
            row.closed_at = utcnow()
            row.final_amount_cents = cents
            row.closing_notes = f"{stype} paid on site"
        db.commit()

        # Excel: notes column filled, summary labels not cut off in column A
        r = client.get(f"{BASE}/workorders", headers=h, params={"period": "all", "format": "xlsx"})
        import openpyxl
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).worksheets[0]
        cells = [c.value for row in ws.iter_rows() for c in row if c.value]
        assert "towing paid on site" in cells and "Notes" in cells
        assert ws.column_dimensions["A"].width >= len("Closed orders") + 2
        r = client.get(f"{BASE}/workorders", headers=h, params={"period": "all", "format": "pdf"})
        assert r.status_code == 200 and r.content[:5] == b"%PDF-"

        rep = client.get(f"{BASE}/workorders", headers=h, params={"period": "all"}).json()
        headers = [c["h"] for c in rep["sections"][0]["columns"]]
        assert headers == ["WO #", "Closed", "Truck", "Shop", "Service type", "Description",
                           "Payment", "Discount", "Final", "Notes"]
        rows = rep["sections"][0]["rows"]
        assert {r[4] for r in rows} == {"Towing", "Truck wash"}
        by_type = {r[0]: (r[1], r[2]) for r in rep["sections"][1]["rows"]}
        assert by_type == {"Towing": (2, 105000), "Truck wash": (1, 9000)}

        # Filter to one service type
        rep = client.get(f"{BASE}/workorders", headers=h,
                         params={"period": "all", "service_type": "towing"}).json()
        assert len(rep["sections"]) == 1
        assert {r[4] for r in rep["sections"][0]["rows"]} == {"Towing"}
        assert ["Service type", "Towing"] in rep["summary"]

        # Catalog exposes the list for the filter
        cat = client.get(BASE, headers=h).json()
        assert {"key": "order_parts", "label": "Order parts"} in cat["service_types"]

    def test_old_priority_and_type_rejected(self, client, db):
        h, v = seed(client, db, "rep-old@example.com")
        for body in ({"priority": "roadside"}, {"service_type": "preventive"}):
            r = client.post("/api/fleet/work-orders", headers=h, json={
                "vehicle_id": v["id"], "description": "Old values", **body})
            assert r.status_code == 422

    def test_unknown_report_and_rbac(self, client, db):
        h, _ = seed(client, db, "rep3@example.com")
        assert client.get(f"{BASE}/nope", headers=h).status_code == 404
        make_user(db, "rep-prov@example.com", role=UserRole.PROVIDER)
        hp = login(client, "rep-prov@example.com")
        assert client.get(BASE, headers=hp).status_code == 403

    def test_loan_report_without_loans_404(self, client, db):
        _, h = fleet_user(client, db, "rep4@example.com")
        add_vehicle(client, h, unit="R2")
        assert client.get(f"{BASE}/loan", headers=h).status_code == 404


class TestReportDates:
    def _expense(self, db, owner, v, desc, when):
        db.add(VehicleExpense(vehicle_id=v["id"], category=ExpenseCategory.TIRES,
                              description=desc, amount_cents=10000,
                              created_by=owner.id, incurred_at=when))

    def test_service_records_custom_dates_and_month_label(self, client, db):
        from datetime import datetime, timezone
        owner, h = fleet_user(client, db, "rep-dates@example.com")
        v = add_vehicle(client, h, unit="D1")
        self._expense(db, owner, v, "March job", datetime(2026, 3, 31, 23, 30, tzinfo=timezone.utc))
        self._expense(db, owner, v, "April job", datetime(2026, 4, 1, 0, 30, tzinfo=timezone.utc))
        db.commit()

        rep = client.get(f"{BASE}/maint", headers=h,
                         params={"date_from": "2026-03-01", "date_to": "2026-03-31"}).json()
        assert [r[3] for r in rep["sections"][0]["rows"]] == ["March job"]  # last day included
        assert ["Period", "March 2026"] in rep["summary"]

        rep = client.get(f"{BASE}/maint", headers=h,
                         params={"date_from": "2026-03-15", "date_to": "2026-04-02"}).json()
        assert len(rep["sections"][0]["rows"]) == 2
        assert ["Period", "Mar 15, 2026 - Apr 2, 2026"] in rep["summary"]

        r = client.get(f"{BASE}/maint", headers=h,
                       params={"date_from": "2026-04-02", "date_to": "2026-03-01"})
        assert r.status_code == 422

    def test_workorders_custom_dates(self, client, db):
        from datetime import datetime, timezone
        from app.models import WorkOrder, WorkOrderStatus
        _, h = fleet_user(client, db, "rep-wodates@example.com")
        v = add_vehicle(client, h, unit="D2")
        for day in (5, 20):
            wo = client.post("/api/fleet/work-orders", headers=h, json={
                "vehicle_id": v["id"], "description": f"job {day}"}).json()
            row = db.get(WorkOrder, wo["id"])
            row.status = WorkOrderStatus.CLOSED
            row.closed_at = datetime(2026, 5, day, 12, tzinfo=timezone.utc)
            row.final_amount_cents = 5000
        db.commit()
        rep = client.get(f"{BASE}/workorders", headers=h,
                         params={"date_from": "2026-05-01", "date_to": "2026-05-10"}).json()
        assert [r[5] for r in rep["sections"][0]["rows"]] == ["job 5"]

    def test_cost_month_range(self, client, db):
        _, h = fleet_user(client, db, "rep-months@example.com")
        add_vehicle(client, h, unit="D3")
        rep = client.get(f"{BASE}/cost", headers=h,
                         params={"month_from": "2026-01", "month_to": "2026-03"}).json()
        assert [r[0] for r in rep["sections"][0]["rows"]] == ["2026-01", "2026-02", "2026-03"]
        assert "Jan 2026 - Mar 2026" in rep["subtitle"]
        # default stays the last 6 months
        assert len(client.get(f"{BASE}/cost", headers=h).json()["sections"][0]["rows"]) == 6
        assert client.get(f"{BASE}/cost", headers=h, params={
            "month_from": "2026-05", "month_to": "2026-01"}).status_code == 422
        assert client.get(f"{BASE}/cost", headers=h, params={
            "month_from": "2020-01", "month_to": "2026-01"}).status_code == 422


class TestBreakdownReport:
    def test_stage_hours_from_status_events(self, client, db):
        from datetime import datetime, timedelta, timezone
        from app.models import WorkOrder, WorkOrderEvent, WorkOrderStatus
        owner, h = fleet_user(client, db, "rep-bd@example.com")
        v = add_vehicle(client, h, unit="B1")
        wo = client.post("/api/fleet/work-orders", headers=h, json={
            "vehicle_id": v["id"], "service_type": "roadside", "description": "Blown tire"}).json()
        row = db.get(WorkOrder, wo["id"])
        t0 = datetime(2026, 6, 1, 8, tzinfo=timezone.utc)
        row.created_at = t0
        for e in db.query(WorkOrderEvent).filter_by(work_order_id=row.id):
            e.created_at = t0
        # open -> looking (1h) -> quote (3h) -> approved (4h) -> in progress (6h)
        # -> ready (16h) -> closed/paid (18h)
        steps = [("open", "looking_for_shop", 1), ("looking_for_shop", "quote_received", 3),
                 ("quote_received", "approved", 4), ("approved", "in_progress", 6),
                 ("in_progress", "ready", 16), ("ready", "closed", 18)]
        for frm, to, hrs in steps:
            db.add(WorkOrderEvent(work_order_id=row.id, actor_id=owner.id, from_status=frm,
                                  to_status=to, created_at=t0 + timedelta(hours=hrs)))
        row.status = WorkOrderStatus.CLOSED
        row.closed_at = t0 + timedelta(hours=18)
        row.final_amount_cents = 45000
        # A second request on the same truck that is still open.
        client.post("/api/fleet/work-orders", headers=h, json={
            "vehicle_id": v["id"], "description": "Still waiting"})
        db.commit()

        rep = client.get(f"{BASE}/breakdown", headers=h, params={"period": "all"}).json()
        cols = [c["h"] for c in rep["sections"][1]["columns"]]
        closed = next(r for r in rep["sections"][1]["rows"] if r[5] == "Paid & closed")
        by = dict(zip(cols, closed))
        assert by["Finding a shop (h)"] == 3.0
        assert by["Quote approval (h)"] == 1.0
        assert by["Waiting to start (h)"] == 2.0
        assert by["In repair (h)"] == 10.0
        assert by["Pickup & payment (h)"] == 2.0
        assert by["Total (h)"] == 18.0 and by["Final"] == 45000

        tcols = [c["h"] for c in rep["sections"][0]["columns"]]
        truck = dict(zip(tcols, rep["sections"][0]["rows"][0]))
        assert truck["Truck"] == "#B1" and truck["Requests"] == 2
        assert truck["Closed"] == 1 and truck["Open"] == 1
        assert truck["Request to payment (h)"] == 18.0 and truck["Total paid"] == 45000
        assert ["Avg request to payment", "18.0 h"] in rep["summary"]

        # Service-type filter narrows to the roadside call; files still build.
        rep = client.get(f"{BASE}/breakdown", headers=h,
                         params={"period": "all", "service_type": "roadside"}).json()
        assert len(rep["sections"][1]["rows"]) == 1
        for fmt, magic in (("xlsx", b"PK"), ("pdf", b"%PDF-")):
            r = client.get(f"{BASE}/breakdown", headers=h, params={"period": "all", "format": fmt})
            assert r.status_code == 200 and r.content.startswith(magic)

    def test_order_closed_without_history_has_total_only(self, client, db):
        from datetime import timedelta
        from app.models import WorkOrder, WorkOrderStatus
        _, h = fleet_user(client, db, "rep-bd2@example.com")
        v = add_vehicle(client, h, unit="B2")
        wo = client.post("/api/fleet/work-orders", headers=h, json={
            "vehicle_id": v["id"], "description": "Imported"}).json()
        row = db.get(WorkOrder, wo["id"])
        row.status = WorkOrderStatus.CLOSED
        row.closed_at = row.created_at + timedelta(hours=5)
        db.commit()
        rep = client.get(f"{BASE}/breakdown", headers=h, params={"period": "all"}).json()
        cols = [c["h"] for c in rep["sections"][1]["columns"]]
        by = dict(zip(cols, rep["sections"][1]["rows"][0]))
        assert by["Total (h)"] == 5.0 and by["In repair (h)"] == ""


class TestInspectionHistory:
    def _pti(self, db, owner, v, when, result="pass", items=None, unit="H1"):
        from app.models import PreTripInspection
        items = items or [{"key": "front", "label": "Front of truck", "status": "ok"}]
        db.add(PreTripInspection(
            owner_user_id=owner.id, vehicle_id=v["id"] if v else None, unit_number=unit,
            driver_name="Rick", inspection_type="pre", result=result,
            defect_count=sum(1 for i in items if i["status"] == "defect"),
            items=items, performed_at=when))

    def test_pending_counts_as_not_passed(self, client, db):
        from datetime import datetime, timezone
        owner, h = fleet_user(client, db, "rep-pend@example.com")
        v = add_vehicle(client, h, unit="H1")
        self._pti(db, owner, v, datetime(2026, 12, 1, 9, tzinfo=timezone.utc), result="pending")
        db.commit()
        r = client.get("/api/fleet/pti/history", headers=h, params={"month": "2026-12"})
        assert r.json()["totals"]["passed"] == 0 and r.json()["totals"]["failed"] == 1

    def test_weeks_and_criteria(self, client, db):
        from datetime import datetime, timezone
        owner, h = fleet_user(client, db, "rep-hist@example.com")
        v = add_vehicle(client, h, unit="H1")
        d = lambda day: datetime(2026, 12, day, 9, tzinfo=timezone.utc)  # noqa: E731
        self._pti(db, owner, v, d(1))                       # Tue, week 1 (Dec 1-6)
        self._pti(db, owner, v, d(8), result="fail", items=[
            {"key": "front", "label": "Front of truck", "status": "ok"},
            {"key": "right_drive", "label": "Right drive tires", "status": "defect"}])
        self._pti(db, owner, v, d(9), items=[
            {"key": "front", "label": "Front of truck", "status": "skipped"}])
        self._pti(db, owner, v, datetime(2026, 11, 30, 9, tzinfo=timezone.utc))  # other month
        db.commit()

        r = client.get("/api/fleet/pti/history", headers=h, params={"month": "2026-12"})
        assert r.status_code == 200
        hist = r.json()
        assert [w["label"] for w in hist["weeks"]] == [
            "Dec 1-6", "Dec 7-13", "Dec 14-20", "Dec 21-27", "Dec 28-31"]
        assert hist["totals"] == {"total": 3, "passed": 2, "failed": 1, "defects": 1, "trucks": 1}
        t = hist["trucks"][0]
        assert t["unit_number"] == "H1" and t["drivers"] == ["Rick"]
        assert [w["total"] for w in t["weeks"]] == [1, 2, 0, 0, 0]
        assert t["weeks"][1]["failed"] == 1
        crit = {c["key"]: c for c in t["criteria"]}
        assert crit["front"]["ok"] == 2 and crit["front"]["skipped"] == 1
        assert crit["front"]["weeks"][1] == {"ok": 1, "defect": 0, "skipped": 1}
        assert crit["right_drive"]["weeks"][1]["defect"] == 1

        # Same data as a downloadable report
        rep = client.get(f"{BASE}/inspections", headers=h, params={"month": "2026-12"}).json()
        assert "December 2026" in rep["subtitle"]
        row = rep["sections"][0]["rows"][0]
        assert row[0] == "#H1" and row[1] == "1" and row[2] == "2 (1 failed)"
        assert rep["sections"][1]["heading"].startswith("Truck #H1")
        r = client.get(f"{BASE}/inspections", headers=h, params={"month": "2026-12", "format": "xlsx"})
        assert r.status_code == 200 and r.content[:2] == b"PK"

    def test_other_carriers_inspections_are_invisible(self, client, db):
        from datetime import datetime, timezone
        owner, h = fleet_user(client, db, "rep-hist2@example.com")
        v = add_vehicle(client, h, unit="H2")
        self._pti(db, owner, v, datetime(2026, 12, 3, 9, tzinfo=timezone.utc), unit="H2")
        db.commit()
        _, h2 = fleet_user(client, db, "rep-hist3@example.com")
        hist = client.get("/api/fleet/pti/history", headers=h2, params={"month": "2026-12"}).json()
        assert hist["trucks"] == [] and hist["totals"]["total"] == 0
        assert client.get("/api/fleet/pti/history", headers=h2,
                          params={"month": "2026-13"}).status_code == 422

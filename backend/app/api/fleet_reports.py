"""Fleet reports: pick a report, filter by truck/period, download XLSX/PDF.

Every number comes from data the carrier entered or the marketplace recorded —
nothing is estimated. format=json returns the same report for the preview UI.
"""
import calendar
import uuid
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.fleet import _last_months, fleet_user
from app.api.fleet_finance import _my_loans, monthly_costs_for
from app.api.fleet_ops import SERVICE_TYPE_LABELS, _collect_service_records, my_deadlines
from app.db import get_db
from app.models import (
    FleetDriver,
    User,
    Vehicle,
    WorkOrder,
    WorkOrderStatus,
    utcnow,
)
from app.services.fleet_history import STAGES, breakdown_analysis, inspection_history
from app.services.loans import amortization
from app.services.report_export import report_to_pdf, report_to_xlsx

router = APIRouter(prefix="/api/fleet/reports", tags=["fleet"])

PERIODS = {"ytd": "This year", "90": "Last 90 days", "30": "Last 30 days", "all": "All time"}

CATALOG = [
    {"key": "loan", "name": "Loan schedule",
     "desc": "Monthly payment, principal, interest and balance for each financed truck.",
     "filters": ["truck"]},
    {"key": "maint", "name": "Service records",
     "desc": "Every repair and service by truck, with shop and cost.",
     "filters": ["truck", "period"]},
    {"key": "workorders", "name": "Work orders",
     "desc": "Closed work orders by service type: shop, payment method, discount and final amount.",
     "filters": ["period", "service_type"]},
    {"key": "cost", "name": "Monthly fleet cost",
     "desc": "Repairs, truck loans and trailer leases, month by month.",
     "filters": ["months"]},
    {"key": "breakdown", "name": "Breakdown analysis",
     "desc": "Time from the request coming in to the payment, stage by stage, for each truck.",
     "filters": ["truck", "service_type", "period"]},
    {"key": "inspections", "name": "Inspection history",
     "desc": "Each truck's inspections for a month, week by week and item by item.",
     "filters": ["truck", "month"]},
    {"key": "compliance", "name": "Deadlines & compliance",
     "desc": "Inspections, insurance, registrations, CDLs and medical cards due in the next 90 days.",
     "filters": []},
    {"key": "drivers", "name": "Driver summary",
     "desc": "Contact, assigned truck, CDL and medical card dates for every driver.",
     "filters": []},
]


MAX_COST_MONTHS = 36


def _period_start(period: str) -> datetime | None:
    now = utcnow()
    if period == "ytd":
        return datetime(now.year, 1, 1, tzinfo=timezone.utc)
    if period in ("90", "30"):
        return now - timedelta(days=int(period))
    return None


class Range:
    """The dates a report covers: a preset period, or explicit calendar dates
    (which win when given). `end` is inclusive to the last instant of the day."""

    def __init__(self, period: str, date_from: date | None, date_to: date | None):
        if date_from and date_to and date_from > date_to:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                "The start date is after the end date")
        if date_from or date_to:
            self.start = (datetime.combine(date_from, time.min, tzinfo=timezone.utc)
                          if date_from else None)
            self.end = (datetime.combine(date_to, time.max, tzinfo=timezone.utc)
                        if date_to else None)
            self.label = _range_label(date_from, date_to)
        else:
            self.start, self.end, self.label = _period_start(period), None, PERIODS[period]


def _fmt_day(d: date) -> str:
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def _range_label(a: date | None, b: date | None) -> str:
    if a and b:
        if a.day == 1 and (a.year, a.month) == (b.year, b.month) \
                and b.day == calendar.monthrange(b.year, b.month)[1]:
            return f"{calendar.month_name[a.month]} {a.year}"  # a whole calendar month
        return f"{_fmt_day(a)} - {_fmt_day(b)}"
    return f"From {_fmt_day(a)}" if a else f"Until {_fmt_day(b)}"


def _parse_month(value: str) -> tuple[int, int]:
    y, m = int(value[:4]), int(value[5:7])
    if not 1 <= m <= 12 or y < 2000:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Bad month")
    return y, m


def _month_span(month_from: str | None, month_to: str | None) -> list[str]:
    """YYYY-MM months from..to inclusive; the last 6 when neither is given."""
    if not month_from and not month_to:
        return _last_months(utcnow(), 6)
    now = utcnow()
    end = _parse_month(month_to) if month_to else (now.year, now.month)
    start = _parse_month(month_from) if month_from else end
    if start > end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "The first month is after the last month")
    out, (y, m) = [], start
    while (y, m) <= end:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        if len(out) > MAX_COST_MONTHS:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                f"Pick {MAX_COST_MONTHS} months or fewer")
    return out


def _month_name(ym: str) -> str:
    return f"{calendar.month_abbr[int(ym[5:7])]} {ym[:4]}"


def _own_unit(db: Session, user: User, vehicle_id: uuid.UUID | None) -> Vehicle | None:
    if vehicle_id is None:
        return None
    v = db.get(Vehicle, vehicle_id)
    if v is None or v.owner_user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vehicle not found")
    return v


def _col(h: str, t: str = "text", w: float = 1.0) -> dict:
    return {"h": h, "t": t, "w": w}


def _money(c: int | None) -> str:
    return f"${(c or 0) / 100:,.2f}"


# ---------------------------------------------------------------- builders

def build_loan(db: Session, user: User, one: Vehicle | None) -> dict:
    loans = _my_loans(db, user)
    if one is not None:
        loans = [(loan, v) for loan, v in loans if v.id == one.id]
    if not loans:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "No loans to report on" if one is None else "No loan on this truck")
    schedules = [(loan, v, amortization(loan)) for loan, v in loans]
    overview_rows = [
        [f"#{v.unit_number}", loan.lender, f"{loan.apr}%", a["payment_cents"],
         f"{a['paid_count']} of {loan.term_months}", a["remaining_cents"], a["payoff_date"]]
        for loan, v, a in schedules
    ]
    sections = [{
        "heading": "Loans overview",
        "columns": [_col("Truck", w=.6), _col("Lender", w=1.8), _col("APR", w=.5),
                    _col("Monthly", "money", .8), _col("Paid", w=.8),
                    _col("Balance", "money", .9), _col("Payoff", "date", .8)],
        "rows": overview_rows,
        "totals": ["Total", "", "", sum(r[3] for r in overview_rows), "",
                   sum(r[5] for r in overview_rows), ""],
    }]
    for loan, v, a in schedules:
        sections.append({
            "heading": f"Truck #{v.unit_number} - {loan.lender} "
                       f"({loan.apr}% APR, {loan.term_months} months from {loan.start_date.date().isoformat()})",
            "columns": [_col("#", "int", .4), _col("Due date", "date", .9),
                        _col("Payment", "money", .9), _col("Principal", "money", .9),
                        _col("Interest", "money", .9), _col("Balance", "money", 1.0),
                        _col("Status", w=.8)],
            "rows": [[r["i"], r["due"], r["payment_cents"], r["principal_cents"],
                      r["interest_cents"], r["balance_cents"],
                      "Paid" if r["paid"] else ("Due next" if r["due"] == a["next_due"] else "Upcoming")]
                     for r in a["rows"]],
            "totals": ["", "Total", sum(r["payment_cents"] for r in a["rows"]),
                       loan.principal_cents, a["interest_total_cents"], "", ""],
        })
    total_balance = sum(a["remaining_cents"] for _, _, a in schedules)
    total_monthly = sum(a["payment_cents"] for _, _, a in schedules)
    return {
        "title": "Loan schedule" + (f" - Truck #{one.unit_number}" if one else ""),
        "subtitle": f"{len(schedules)} financed truck{'s' if len(schedules) != 1 else ''}"
                    " - payments count as made once their due date passes",
        "summary": [["Trucks financed", str(len(schedules))],
                    ["Monthly payments", _money(total_monthly)],
                    ["Balance left", _money(total_balance)],
                    ["Total interest", _money(sum(a["interest_total_cents"] for _, _, a in schedules))]],
        "sections": sections,
    }


def build_maint(db: Session, user: User, one: Vehicle | None, rng: Range) -> dict:
    records = _collect_service_records(db, user, one.id if one else None,
                                       date_from=rng.start, date_to=rng.end)
    rows = [[
        (r["date"] or "")[:10],
        f"#{r['unit_number']}" if r.get("unit_number") else "",
        r.get("type_label") or "Logged",
        r.get("description") or "",
        r.get("shop_name") or ("Logged manually" if r["kind"] == "logged" else ""),
        round(r["odometer_miles"]) if r.get("odometer_miles") is not None else "",
        r["amount_cents"] or 0,
    ] for r in records]
    total = sum(r[6] for r in rows)
    return {
        "title": "Service records" + (f" - Truck #{one.unit_number}" if one else ""),
        "subtitle": f"{'Truck #' + one.unit_number if one else 'All trucks'} - {rng.label}",
        "summary": [["Records", str(len(rows))], ["Total cost", _money(total)],
                    ["Trucks", str(len({r[1] for r in rows if r[1]}))],
                    ["Period", rng.label]],
        "sections": [{
            "heading": "Repairs and service",
            "columns": [_col("Date", "date", .8), _col("Truck", w=.55), _col("Type", w=.9),
                        _col("Description", w=2.2), _col("Where", w=1.6),
                        _col("Odometer (mi)", "int", .9), _col("Amount", "money", .8)],
            "rows": rows,
            "totals": ["Total", "", "", "", "", "", total],
        }],
    }


def build_workorders(db: Session, user: User, rng: Range,
                     service_type: str | None = None) -> dict:
    q = select(WorkOrder).where(WorkOrder.owner_user_id == user.id,
                                WorkOrder.status == WorkOrderStatus.CLOSED)
    if rng.start is not None:
        q = q.where(WorkOrder.closed_at >= rng.start)
    if rng.end is not None:
        q = q.where(WorkOrder.closed_at <= rng.end)
    if service_type:
        q = q.where(WorkOrder.service_type == service_type)
    orders = db.execute(q.order_by(WorkOrder.closed_at.desc())).scalars().all()
    units = {v.id: v.unit_number for v in db.execute(
        select(Vehicle).where(Vehicle.owner_user_id == user.id)).scalars()}
    pay_labels = {"driver_paid": "Paid by Driver", "efs": "EFS", "comchek": "Comchek",
                  "zelle": "Zelle", "ach": "ACH"}
    # Column order follows the client's layout:
    # WO # | Closed | Truck | Shop | Service type | Description | Payment | Discount | Final | Notes
    TYPE, DISCOUNT, FINAL = 4, 7, 8
    rows = [[
        f"WO-{wo.wo_number}",
        wo.closed_at.date().isoformat() if wo.closed_at else "",
        f"#{units.get(wo.vehicle_id, '')}" if wo.vehicle_id else "",
        wo.shop_name or "",
        SERVICE_TYPE_LABELS.get(wo.service_type.value, wo.service_type.value),
        (wo.description or "")[:120],
        pay_labels.get(wo.payment_method.value if wo.payment_method else "", ""),
        wo.discount_cents or 0,
        wo.final_amount_cents or 0,
        (wo.closing_notes or "").strip(),
    ] for wo in orders]
    total = sum(r[FINAL] for r in rows)

    by_type: dict[str, list[int]] = {}
    for r in rows:
        agg = by_type.setdefault(r[TYPE], [0, 0])
        agg[0] += 1
        agg[1] += r[FINAL]
    type_rows = [[label, n, cents] for label, (n, cents) in
                 sorted(by_type.items(), key=lambda kv: -kv[1][1])]

    scope = SERVICE_TYPE_LABELS[service_type] if service_type else "All service types"
    sections = [{
        "heading": "Closed work orders",
        "columns": [_col("WO #", w=.55), _col("Closed", "date", .75), _col("Truck", w=.5),
                    _col("Shop", w=1.2), _col("Service type", w=.95),
                    _col("Description", w=1.6), _col("Payment", w=.75),
                    _col("Discount", "money", .7), _col("Final", "money", .7),
                    _col("Notes", w=1.4)],
        "rows": rows,
        "totals": ["Total", "", "", "", "", "", "", sum(r[DISCOUNT] for r in rows), total, ""],
    }]
    if not service_type and type_rows:
        sections.append({
            "heading": "By service type",
            "columns": [_col("Service type", w=1.4), _col("Orders", "int", .7),
                        _col("Total paid", "money", 1.0)],
            "rows": type_rows,
            "totals": ["Total", len(rows), total],
        })
    return {
        "title": "Work orders",
        "subtitle": f"Closed work orders - {scope} - {rng.label}",
        "summary": [["Closed orders", str(len(rows))], ["Total paid", _money(total)],
                    ["Discounts", _money(sum(r[7] for r in rows))],
                    ["Service type", scope]],
        "sections": sections,
    }


def build_cost(db: Session, user: User, months: list[str] | None = None) -> dict:
    explicit = months is not None
    months = months or _last_months(utcnow(), 6)
    data = monthly_costs_for(db, user, months)
    rows = [[m["month"], m["repairs_cents"], m["loans_cents"], m["leases_cents"], m["total_cents"]]
            for m in data["months"]]
    n = len(months)
    if not explicit:
        span = "Last 6 months"
    elif n == 1:
        span = _month_name(months[0])
    else:
        span = f"{_month_name(months[0])} - {_month_name(months[-1])}"
    return {
        "title": "Monthly fleet cost",
        "subtitle": f"{span} - loan and lease columns are current monthly commitments",
        "summary": [[f"{n}-month total" if n != 1 else "Month total",
                     _money(sum(r[4] for r in rows))],
                    ["Fixed costs / month", _money(data["loan_monthly_cents"] + data["lease_monthly_cents"])],
                    ["Financed trucks", str(data["financed_trucks"])],
                    ["Leased trailers", str(data["leased_trailers"])]],
        "sections": [{
            "heading": "By month",
            "columns": [_col("Month", w=.9), _col("Repairs", "money"), _col("Truck loans", "money"),
                        _col("Trailer leases", "money"), _col("Total", "money")],
            "rows": rows,
            "totals": ["Total", sum(r[1] for r in rows), sum(r[2] for r in rows),
                       sum(r[3] for r in rows), sum(r[4] for r in rows)],
        }],
    }


def build_compliance(db: Session, user: User) -> dict:
    items = my_deadlines(user=user, db=db)
    status_label = {"overdue": "Overdue", "due_soon": "Due soon", "upcoming": "Upcoming"}
    rows = [[
        x["kind"].replace("_", " "),
        x["ref"],
        x["label"],
        x["days_left"] if x["days_left"] is not None else "",
        status_label.get(x["status"], x["status"]),
    ] for x in items]
    return {
        "title": "Deadlines & compliance",
        "subtitle": "Documents, inspections and renewals due in the next 90 days, plus anything overdue",
        "summary": [["Overdue", str(sum(1 for r in rows if r[4] == "Overdue"))],
                    ["Due in 30 days", str(sum(1 for r in rows if r[4] == "Due soon"))],
                    ["Upcoming", str(sum(1 for r in rows if r[4] == "Upcoming"))],
                    ["Items", str(len(rows))]],
        "sections": [{
            "heading": "Deadlines",
            "columns": [_col("Type", w=1.1), _col("Unit / driver", w=1.0), _col("Item", w=2.0),
                        _col("Days left", "int", .6), _col("Status", w=.7)],
            "rows": rows,
            "totals": None,
        }],
    }


def build_drivers(db: Session, user: User) -> dict:
    drivers = db.execute(
        select(FleetDriver).where(FleetDriver.owner_user_id == user.id)
        .order_by(FleetDriver.name)
    ).scalars().all()
    units = {v.id: v.unit_number for v in db.execute(
        select(Vehicle).where(Vehicle.owner_user_id == user.id)).scalars()}
    rows = [[
        d.name, d.phone or "", f"#{units.get(d.assigned_vehicle_id, '')}" if d.assigned_vehicle_id else "",
        d.status, d.cdl_number or "",
        d.cdl_expires_at.date().isoformat() if d.cdl_expires_at else "",
        d.medical_card_expires_at.date().isoformat() if d.medical_card_expires_at else "",
        d.hired_at.date().isoformat() if d.hired_at else "",
    ] for d in drivers]
    now = utcnow()
    due = sum(1 for d in drivers for dt in (d.cdl_expires_at, d.medical_card_expires_at)
              if dt is not None and (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt)
              <= now + timedelta(days=30))
    return {
        "title": "Driver summary",
        "subtitle": f"{len(rows)} drivers on the roster",
        "summary": [["Drivers", str(len(rows))],
                    ["Active", str(sum(1 for d in drivers if d.status == "active"))],
                    ["Docs due in 30 days", str(due)]],
        "sections": [{
            "heading": "Drivers",
            "columns": [_col("Driver", w=1.4), _col("Phone", w=1.0), _col("Truck", w=.55),
                        _col("Status", w=.7), _col("CDL #", w=1.0),
                        _col("CDL expires", "date", .9), _col("Medical expires", "date", .95),
                        _col("Hired", "date", .8)],
            "rows": rows,
            "totals": None,
        }],
    }


def _hours(h: float | None) -> float | str:
    return round(h, 1) if h is not None else ""


def build_breakdown(db: Session, user: User, one: Vehicle | None, rng: Range,
                    service_type: str | None = None) -> dict:
    """Request-to-payment timing per truck and per work order."""
    data = breakdown_analysis(db, user, date_from=rng.start, date_to=rng.end,
                              vehicle_id=one.id if one else None, service_type=service_type)
    stage_cols = [_col(f"{label} (h)", "dec1", .85) for _, label in STAGES]

    truck_rows = []
    for t in data["trucks"]:
        staged = t["staged"]
        truck_rows.append([
            f"#{t['unit_number']}" if t["unit_number"] else "Trailer only",
            t["requests"], t["closed"], t["open"],
            *[_hours(t["stage_hours"][k] / staged) if staged else "" for k, _ in STAGES],
            _hours(t["closed_hours"] / t["closed"]) if t["closed"] else "",
            _hours(t["longest_hours"]) if t["closed"] else "",
            round((t["closed_hours"] + t["open_hours"]) / 24, 1),
            t["paid_cents"],
        ])

    order_rows = []
    for r in data["orders"]:
        wo = r["wo"]
        detail = r["has_stage_detail"]
        order_rows.append([
            f"WO-{wo.wo_number}",
            f"#{r['unit_number']}" if r["unit_number"] else "",
            SERVICE_TYPE_LABELS.get(wo.service_type.value, wo.service_type.value),
            r["requested_at"].strftime("%Y-%m-%d %H:%M"),
            r["finished_at"].strftime("%Y-%m-%d %H:%M") if r["finished_at"] else "",
            "Paid & closed" if r["closed"] else wo.status.value.replace("_", " ").capitalize(),
            *[_hours(r["stage_hours"][k]) if detail else "" for k, _ in STAGES],
            _hours(r["total_hours"]),
            (wo.final_amount_cents or 0) if r["closed"] else "",
        ])

    closed = [r for r in data["orders"] if r["closed"]]
    avg = sum(r["total_hours"] for r in closed) / len(closed) if closed else None
    scope = SERVICE_TYPE_LABELS[service_type] if service_type else "All service types"
    n_stage = len(STAGES)
    return {
        "title": "Breakdown analysis" + (f" - Truck #{one.unit_number}" if one else ""),
        "subtitle": f"Request to payment - {scope} - requested {rng.label}"
                    " - hours are clock time between recorded status changes",
        "summary": [["Requests", str(len(data["orders"]))],
                    ["Paid & closed", str(len(closed))],
                    ["Avg request to payment", f"{avg:.1f} h" if avg is not None else "-"],
                    ["Still open", str(len(data["orders"]) - len(closed))]],
        "sections": [{
            "heading": "By truck (averages per closed order)",
            "columns": [_col("Truck", w=.7), _col("Requests", "int", .6),
                        _col("Closed", "int", .55), _col("Open", "int", .5),
                        *stage_cols,
                        _col("Request to payment (h)", "dec1", 1.0),
                        _col("Longest (h)", "dec1", .7),
                        _col("Total downtime (days)", "dec1", .9),
                        _col("Total paid", "money", .8)],
            "rows": truck_rows,
            "totals": ["Total", sum(r[1] for r in truck_rows), sum(r[2] for r in truck_rows),
                       sum(r[3] for r in truck_rows), *[""] * n_stage,
                       _hours(avg), "",
                       round(sum(r[-2] for r in truck_rows), 1),
                       sum(r[-1] for r in truck_rows)] if truck_rows else None,
        }, {
            "heading": "By work order",
            "columns": [_col("WO #", w=.55), _col("Truck", w=.5), _col("Service type", w=.9),
                        _col("Requested", w=1.05), _col("Paid", w=1.05), _col("Status", w=.9),
                        *stage_cols,
                        _col("Total (h)", "dec1", .7), _col("Final", "money", .7)],
            "rows": order_rows,
            "totals": None,
        }],
    }


def build_inspections(db: Session, user: User, one: Vehicle | None, month: str | None) -> dict:
    """A month of inspections per truck, week by week and item by item."""
    now = utcnow()
    y, m = _parse_month(month) if month else (now.year, now.month)
    hist = inspection_history(db, user, y, m, one.id if one else None)
    week_cols = [_col(w["label"], w=.8) for w in hist["weeks"]]

    def week_text(c: dict) -> str:
        if not c["total"]:
            return ""
        return f"{c['total']}" + (f" ({c['failed']} failed)" if c["failed"] else "")

    def crit_text(c: dict) -> str:
        parts = []
        if c["ok"]:
            parts.append(f"{c['ok']} ok")
        if c["defect"]:
            parts.append(f"{c['defect']} defect")
        if c["skipped"]:
            parts.append(f"{c['skipped']} skipped")
        return ", ".join(parts)

    def unit(t: dict) -> str:
        return f"#{t['unit_number']}" if t["unit_number"] else "No truck"

    tot = hist["totals"]
    sections = [{
        "heading": "Inspections per truck by week",
        "columns": [_col("Truck", w=.7), *week_cols, _col("Total", "int", .5),
                    _col("Passed", "int", .55), _col("Failed", "int", .55),
                    _col("Defects", "int", .55), _col("Drivers", w=1.4)],
        "rows": [[unit(t), *[week_text(w) for w in t["weeks"]], t["total"], t["passed"],
                  t["failed"], t["defects"], ", ".join(t["drivers"])] for t in hist["trucks"]],
        "totals": ["Total", *[""] * len(week_cols), tot["total"], tot["passed"],
                   tot["failed"], tot["defects"], ""] if hist["trucks"] else None,
    }]
    for t in hist["trucks"]:
        sections.append({
            "heading": f"Truck {unit(t)} - checklist items by week",
            "columns": [_col("Item", w=1.5), *week_cols, _col("OK", "int", .45),
                        _col("Defect", "int", .5), _col("Skipped", "int", .55)],
            "rows": [[c["label"], *[crit_text(w) for w in c["weeks"]],
                      c["ok"], c["defect"], c["skipped"]] for c in t["criteria"]],
            "totals": None,
        })
    return {
        "title": "Inspection history" + (f" - Truck #{one.unit_number}" if one else ""),
        "subtitle": f"{hist['month_label']} - pre-trip and post-trip inspections sent by drivers",
        "summary": [["Inspections", str(tot["total"])], ["Passed", str(tot["passed"])],
                    ["Failed", str(tot["failed"])], ["Trucks inspected", str(tot["trucks"])]],
        "sections": sections,
    }


# ---------------------------------------------------------------- endpoints

@router.get("")
def report_catalog(user: User = Depends(fleet_user), db: Session = Depends(get_db)):
    vehicles = db.execute(
        select(Vehicle).where(Vehicle.owner_user_id == user.id)
        .order_by(Vehicle.unit_number)
    ).scalars().all()
    financed = {loan.vehicle_id for loan, _ in _my_loans(db, user)}
    return {
        "reports": CATALOG,
        "periods": [{"key": k, "label": v} for k, v in PERIODS.items()],
        "service_types": [{"key": k, "label": v} for k, v in SERVICE_TYPE_LABELS.items()],
        "trucks": [{"vehicle_id": str(v.id), "unit_number": v.unit_number,
                    "financed": v.id in financed} for v in vehicles],
    }


@router.get("/{key}")
def get_report(key: str,
               format: str = Query(default="json", pattern="^(json|xlsx|pdf)$"),
               vehicle_id: uuid.UUID | None = Query(default=None),
               period: str = Query(default="ytd", pattern="^(ytd|90|30|all)$"),
               date_from: date | None = Query(default=None),
               date_to: date | None = Query(default=None),
               month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
               month_from: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
               month_to: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
               service_type: str | None = Query(
                   default=None,
                   pattern="^(repair|pm|inspection|roadside|towing|parking|truck_wash|order_parts)$"),
               user: User = Depends(fleet_user), db: Session = Depends(get_db)):
    one = _own_unit(db, user, vehicle_id)
    rng = Range(period, date_from, date_to)
    if key == "loan":
        rep = build_loan(db, user, one)
    elif key == "maint":
        rep = build_maint(db, user, one, rng)
    elif key == "workorders":
        rep = build_workorders(db, user, rng, service_type)
    elif key == "cost":
        rep = build_cost(db, user, _month_span(month_from, month_to)
                         if (month_from or month_to) else None)
    elif key == "breakdown":
        rep = build_breakdown(db, user, one, rng, service_type)
    elif key == "inspections":
        rep = build_inspections(db, user, one, month)
    elif key == "compliance":
        rep = build_compliance(db, user)
    elif key == "drivers":
        rep = build_drivers(db, user)
    else:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown report")

    if format == "json":
        return rep
    stamp = utcnow().date().isoformat()
    safe_title = rep["title"].replace("&", "and").replace("#", "")
    if format == "xlsx":
        data = report_to_xlsx(rep)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        name = f"YourFleet {safe_title} {stamp}.xlsx"
    else:
        data = report_to_pdf(rep)
        media = "application/pdf"
        name = f"YourFleet {safe_title} {stamp}.pdf"
    return Response(content=data, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})

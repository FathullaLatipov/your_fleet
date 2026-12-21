"""Per-truck history roll-ups used by the Inspections page and the reports.

- Inspection history: for one month, each truck's inspections bucketed by week,
  down to the individual checklist item (criterion).
- Breakdown timeline: how long each work order spent in every stage, from the
  request coming in to the payment being recorded at close.

Everything is computed from stored rows (inspections, work-order status events);
nothing is estimated.
"""
from __future__ import annotations

import calendar
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    PreTripInspection,
    User,
    Vehicle,
    WorkOrder,
    WorkOrderEvent,
    WorkOrderStatus,
    utcnow,
)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------ inspections

def month_weeks(year: int, month: int) -> list[tuple[date, date]]:
    """Monday-to-Sunday weeks clipped to the month, e.g. Dec 2026 ->
    [(Dec 1, Dec 6), (Dec 7, Dec 13), ...]."""
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    out, start = [], first
    while start <= last:
        end = min(start + timedelta(days=6 - start.weekday()), last)
        out.append((start, end))
        start = end + timedelta(days=1)
    return out


def _week_label(a: date, b: date) -> str:
    mon = a.strftime("%b")
    return f"{mon} {a.day}" if a == b else f"{mon} {a.day}-{b.day}"


def _week_cell() -> dict:
    return {"total": 0, "passed": 0, "failed": 0, "defects": 0, "pre": 0, "post": 0}


def _crit_cell() -> dict:
    return {"ok": 0, "defect": 0, "skipped": 0}


def inspection_history(db: Session, user: User, year: int, month: int,
                       vehicle_id: uuid.UUID | None = None) -> dict:
    """One month of inspections per truck: weekly counts plus a criterion-by-week
    grid (how often each checklist item was OK / a defect / skipped)."""
    weeks = month_weeks(year, month)
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = datetime.combine(weeks[-1][1] + timedelta(days=1), datetime.min.time(),
                           tzinfo=timezone.utc)
    q = select(PreTripInspection).where(
        PreTripInspection.owner_user_id == user.id,
        PreTripInspection.performed_at >= start,
        PreTripInspection.performed_at < end,
    )
    if vehicle_id is not None:
        q = q.where(PreTripInspection.vehicle_id == vehicle_id)
    rows = db.execute(q.order_by(PreTripInspection.performed_at)).scalars().all()

    def week_of(d: date) -> int:
        for i, (a, b) in enumerate(weeks):
            if a <= d <= b:
                return i
        return len(weeks) - 1

    trucks: dict[str, dict] = {}
    for p in rows:
        # Group by the truck row when there is one; inspections filed without a
        # truck (or whose truck was deleted) fall back to the unit text.
        gid = str(p.vehicle_id) if p.vehicle_id else f"unit:{p.unit_number or ''}"
        t = trucks.get(gid)
        if t is None:
            t = trucks[gid] = {
                "vehicle_id": str(p.vehicle_id) if p.vehicle_id else None,
                "unit_number": p.unit_number,
                **_week_cell(),
                "weeks": [_week_cell() for _ in weeks],
                "criteria": {},
                "drivers": [],
                "last_at": None,
            }
        w = week_of(_aware(p.performed_at).date())
        for cell in (t, t["weeks"][w]):
            cell["total"] += 1
            cell["passed" if p.result == "pass" else "failed"] += 1
            cell["defects"] += p.defect_count or 0
            cell["post" if p.inspection_type == "post" else "pre"] += 1
        if p.driver_name and p.driver_name not in t["drivers"]:
            t["drivers"].append(p.driver_name)
        t["last_at"] = _aware(p.performed_at).isoformat()
        for it in (p.items or []):
            if not isinstance(it, dict):
                continue
            key = str(it.get("key") or it.get("label") or "")
            if not key:
                continue
            c = t["criteria"].get(key)
            if c is None:
                c = t["criteria"][key] = {
                    "key": key, "label": it.get("label") or key, **_crit_cell(),
                    "weeks": [_crit_cell() for _ in weeks],
                }
            st = it.get("status")
            st = st if st in ("ok", "defect", "skipped") else "ok"
            c[st] += 1
            c["weeks"][w][st] += 1

    out_trucks = []
    for t in trucks.values():
        t["criteria"] = list(t["criteria"].values())
        out_trucks.append(t)
    out_trucks.sort(key=lambda t: (t["unit_number"] is None, t["unit_number"] or ""))
    return {
        "month": f"{year:04d}-{month:02d}",
        "month_label": f"{calendar.month_name[month]} {year}",
        "weeks": [{"label": _week_label(a, b), "start": a.isoformat(), "end": b.isoformat()}
                  for a, b in weeks],
        "totals": {
            "total": sum(t["total"] for t in out_trucks),
            "passed": sum(t["passed"] for t in out_trucks),
            "failed": sum(t["failed"] for t in out_trucks),
            "defects": sum(t["defects"] for t in out_trucks),
            "trucks": len(out_trucks),
        },
        "trucks": out_trucks,
    }


# -------------------------------------------------------- breakdown timeline

# Work-order status -> the stage of the breakdown it belongs to, in order.
STAGES: list[tuple[str, str]] = [
    ("find_shop", "Finding a shop"),
    ("approval", "Quote approval"),
    ("wait_start", "Waiting to start"),
    ("repair", "In repair"),
    ("payment", "Pickup & payment"),
]
_STATUS_STAGE = {
    WorkOrderStatus.OPEN.value: "find_shop",
    WorkOrderStatus.LOOKING_FOR_SHOP.value: "find_shop",
    WorkOrderStatus.QUOTE_RECEIVED.value: "approval",
    WorkOrderStatus.APPROVED.value: "wait_start",
    WorkOrderStatus.IN_PROGRESS.value: "repair",
    WorkOrderStatus.READY.value: "payment",
}


def work_order_timeline(wo: WorkOrder, events: list[WorkOrderEvent],
                        now: datetime | None = None) -> dict:
    """Hours a work order spent in each stage, from the request (created_at) to
    the close/payment (closed_at) — or to now while it is still open.

    Walks the recorded status changes in order, so an order that went back to
    "looking for shop" after a declined quote has that time counted where it was
    actually spent. Time with no status history (orders closed outside the normal
    flow) stays in the total only.
    """
    now = now or utcnow()
    started = _aware(wo.created_at)
    closed = wo.status == WorkOrderStatus.CLOSED and wo.closed_at is not None
    finished = _aware(wo.closed_at) if closed else now
    seconds = {k: 0.0 for k, _ in STAGES}

    changes = sorted((e for e in events if e.to_status), key=lambda e: _aware(e.created_at))
    cursor, current = started, WorkOrderStatus.OPEN.value
    for e in changes:
        at = min(max(_aware(e.created_at), cursor), finished)
        stage = _STATUS_STAGE.get(current)
        if stage:
            seconds[stage] += (at - cursor).total_seconds()
        cursor, current = at, e.to_status
    # Tail: from the last change to the end, unless the last change WAS the close.
    stage = _STATUS_STAGE.get(current)
    has_history = len(changes) > 1
    if stage and (has_history or not closed):
        seconds[stage] += (finished - cursor).total_seconds()

    total = max((finished - started).total_seconds(), 0.0)
    return {
        "closed": closed,
        "requested_at": started,
        "finished_at": finished if closed else None,
        "total_hours": total / 3600,
        "stage_hours": {k: v / 3600 for k, v in seconds.items()},
        # Stage split is only meaningful when status changes were recorded.
        "has_stage_detail": has_history or not closed,
    }


def breakdown_analysis(db: Session, user: User, *, date_from: datetime | None = None,
                       date_to: datetime | None = None, vehicle_id: uuid.UUID | None = None,
                       service_type: str | None = None) -> dict:
    """Request-to-payment timing for every work order requested in the range,
    plus the per-truck roll-up."""
    q = select(WorkOrder).where(WorkOrder.owner_user_id == user.id)
    if date_from is not None:
        q = q.where(WorkOrder.created_at >= date_from)
    if date_to is not None:
        q = q.where(WorkOrder.created_at <= date_to)
    if vehicle_id is not None:
        q = q.where(WorkOrder.vehicle_id == vehicle_id)
    if service_type:
        q = q.where(WorkOrder.service_type == service_type)
    orders = db.execute(q.order_by(WorkOrder.created_at.desc())).scalars().all()

    events: dict[uuid.UUID, list[WorkOrderEvent]] = {}
    if orders:
        for e in db.execute(select(WorkOrderEvent).where(
                WorkOrderEvent.work_order_id.in_([o.id for o in orders]))).scalars():
            events.setdefault(e.work_order_id, []).append(e)
    units = {v.id: v.unit_number for v in db.execute(
        select(Vehicle).where(Vehicle.owner_user_id == user.id)).scalars()}

    now = utcnow()
    rows, trucks = [], {}
    for wo in orders:
        tl = work_order_timeline(wo, events.get(wo.id, []), now)
        unit = units.get(wo.vehicle_id) if wo.vehicle_id else None
        rows.append({"wo": wo, "unit_number": unit, **tl})
        gid = str(wo.vehicle_id) if wo.vehicle_id else "trailer"
        t = trucks.setdefault(gid, {
            "vehicle_id": str(wo.vehicle_id) if wo.vehicle_id else None,
            "unit_number": unit, "requests": 0, "closed": 0, "open": 0,
            "closed_hours": 0.0, "open_hours": 0.0, "paid_cents": 0,
            "stage_hours": {k: 0.0 for k, _ in STAGES}, "staged": 0,
            "longest_hours": 0.0,
        })
        t["requests"] += 1
        if tl["closed"]:
            t["closed"] += 1
            t["closed_hours"] += tl["total_hours"]
            t["paid_cents"] += wo.final_amount_cents or 0
            t["longest_hours"] = max(t["longest_hours"], tl["total_hours"])
            if tl["has_stage_detail"]:
                t["staged"] += 1
                for k, _ in STAGES:
                    t["stage_hours"][k] += tl["stage_hours"][k]
        else:
            t["open"] += 1
            t["open_hours"] += tl["total_hours"]
    truck_rows = sorted(trucks.values(),
                        key=lambda t: -(t["closed_hours"] + t["open_hours"]))
    return {"orders": rows, "trucks": truck_rows}

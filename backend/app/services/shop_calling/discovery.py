"""Find the nearby shops to call for a work order.

Maps the work order's service type to candidate business categories, searches
outward from the truck's location in widening rings (reusing geo.py), keeps only
shops with a phone, and returns the nearest few.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.models import WorkOrderServiceType
from app.services.geo import METERS_PER_MILE, SearchFilters, resolve_query, search_businesses

# Which business categories answer each work-order service type. There is no
# "tire" work-order service type, so a tire problem arrives as REPAIR/ROADSIDE —
# both include the `tire` category so tire shops are reached.
SERVICE_CATEGORY_MAP: dict[WorkOrderServiceType, list[str]] = {
    WorkOrderServiceType.REPAIR: ["truck_trailer", "mobile_mechanic", "tire"],
    WorkOrderServiceType.PM: ["truck_trailer", "mobile_mechanic"],
    WorkOrderServiceType.INSPECTION: ["truck_trailer"],
    WorkOrderServiceType.ROADSIDE: ["mobile_mechanic", "towing", "tire", "truck_trailer"],
    WorkOrderServiceType.TOWING: ["towing"],
    WorkOrderServiceType.TRUCK_WASH: ["other", "truck_trailer"],
    WorkOrderServiceType.PARKING: ["truck_trailer", "other"],
    WorkOrderServiceType.ORDER_PARTS: ["truck_trailer"],
}
_DEFAULT_CATEGORIES = ["truck_trailer", "mobile_mechanic", "tire"]

DEFAULT_RADIUS_STEPS: tuple[float, ...] = (50.0, 100.0, 150.0, 300.0)


@dataclass
class CandidateShop:
    business_id: object | None  # uuid.UUID
    name: str
    phone: str
    lat: float
    lng: float
    distance_mi: float


def _haversine_mi(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r_m = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return (2 * r_m * math.asin(math.sqrt(a))) / METERS_PER_MILE


def ensure_location(db: Session, wo) -> bool:
    """Make sure the work order has lat/lng. If missing, geocode location_text.
    Returns True when a point is available afterwards, False otherwise."""
    if wo.location_lat is not None and wo.location_lng is not None:
        return True
    text = (wo.location_text or "").strip()
    if not text:
        return False
    res = resolve_query(db, text)
    if res.get("mode") == "point" and res.get("lat") is not None:
        wo.location_lat = res["lat"]
        wo.location_lng = res["lng"]
        return True
    return False


def categories_for(service_type: WorkOrderServiceType) -> list[str]:
    return SERVICE_CATEGORY_MAP.get(service_type, _DEFAULT_CATEGORIES)


def find_candidate_shops(
    db: Session, wo, *, max_shops: int,
    radius_steps: tuple[float, ...] = DEFAULT_RADIUS_STEPS,
) -> list[CandidateShop]:
    """Nearest shops (with a phone) matching the work order's service type.

    Widens the search radius through `radius_steps`, stopping once `max_shops`
    distinct shops are found. Returns [] when the work order has no location."""
    if wo.location_lat is None or wo.location_lng is None:
        return []
    lat, lng = float(wo.location_lat), float(wo.location_lng)
    cats = categories_for(wo.service_type)

    best: dict[object, CandidateShop] = {}
    for radius in radius_steps:
        for cat in cats:
            rows, _ = search_businesses(db, SearchFilters(
                lat=lat, lng=lng, radius_miles=radius, category=cat,
                sort="distance", limit=max_shops * 3,
            ))
            for r in rows:
                phone = (r.get("phone") or "").strip()
                if not phone:
                    continue
                bid = r["id"]
                if bid in best:
                    continue
                r_lat, r_lng = r.get("lat"), r.get("lng")
                if r_lat is None or r_lng is None:
                    continue
                best[bid] = CandidateShop(
                    business_id=bid, name=r.get("name") or "Shop", phone=phone,
                    lat=float(r_lat), lng=float(r_lng),
                    distance_mi=_haversine_mi(lat, lng, float(r_lat), float(r_lng)),
                )
        if len(best) >= max_shops:
            break

    ranked = sorted(best.values(), key=lambda c: c.distance_mi)
    return ranked[:max_shops]

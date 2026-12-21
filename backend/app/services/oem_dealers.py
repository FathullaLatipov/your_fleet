"""OEM truck dealer locations: load app/data/oem_dealers.json into businesses.

The file is built from the dealer groups' own location pages (and OpenStreetMap
for Rush Truck Centers) — see the "source" field on each record. Loading is an
upsert, so it can be re-run after the file is refreshed:

- a branch already loaded by an earlier run (same group, same spot) is updated;
- a shop that is already in the directory at that spot under a matching name is
  flagged as the OEM dealer instead of being duplicated;
- anything else is inserted as a new published listing.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.importer.normalize import haversine_m, normalize_name
from app.models import Business, BusinessCategory
from app.services.google_places import name_similarity

DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "oem_dealers.json"

SAME_BRANCH_M = 250.0     # an earlier import of the same group's branch
SAME_SHOP_M = 200.0       # an existing directory listing for the same business
MIN_NAME_SIMILARITY = 0.4
_CELL = 0.01              # grid cell in degrees (~1.1 km) for the proximity index


@dataclass
class SeedReport:
    added: int = 0
    updated: int = 0
    merged: int = 0     # flagged an existing directory listing
    skipped: int = 0    # record without a name or coordinates
    by_group: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"added": self.added, "updated": self.updated, "merged": self.merged,
                "skipped": self.skipped, "by_group": dict(sorted(self.by_group.items()))}


def load_records(path: Path | None = None) -> list[dict]:
    p = path or DATA_FILE
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []


def _cell(lat: float, lng: float) -> tuple[int, int]:
    return (int(lat // _CELL), int(lng // _CELL))


def _nearby(index: dict, lat: float, lng: float):
    cx, cy = _cell(lat, lng)
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            yield from index.get((cx + dx, cy + dy), ())


def _digits(phone: str | None) -> str | None:
    d = "".join(ch for ch in (phone or "") if ch.isdigit())
    return d[-10:] if len(d) >= 10 else None


def _fill(b: Business, rec: dict, *, overwrite: bool) -> None:
    """Copy the feed's facts onto a listing. A listing someone else owns or that
    came from the main directory only gets gaps filled, never overwritten."""
    def put(attr: str, value) -> None:
        if value in (None, "", [], {}):
            return
        if overwrite or getattr(b, attr) in (None, "", [], {}):
            setattr(b, attr, value)

    put("address_raw", rec.get("address_full") or rec.get("address"))
    put("city", rec.get("city"))
    put("state", (rec.get("state") or "")[:2].upper() or None)
    put("zip_code", (rec.get("zip") or "")[:10] or None)
    put("phone", (rec.get("phone") or "")[:32] or None)
    put("phone_normalized", _digits(rec.get("phone")))
    put("website", (rec.get("website") or "")[:512] or None)
    put("hours", rec.get("hours"))
    b.is_oem_dealer = True
    b.oem_brands = sorted(set(b.oem_brands or []) | set(rec.get("brands") or [])) or None
    b.dealer_group = (rec.get("group") or "")[:128] or b.dealer_group


def seed_oem_dealers(db: Session, records: list[dict]) -> SeedReport:
    """Upsert dealer branches. The caller commits (or rolls back for a dry run)."""
    report = SeedReport()
    index: dict[tuple[int, int], list[Business]] = {}
    for b in db.execute(select(Business)).scalars():
        index.setdefault(_cell(b.lat, b.lng), []).append(b)

    for rec in records:
        name, lat, lng = (rec.get("name") or "").strip(), rec.get("lat"), rec.get("lng")
        if not name or lat is None or lng is None:
            report.skipped += 1
            continue
        group = rec.get("group") or ""
        report.by_group[group] = report.by_group.get(group, 0) + 1

        same_branch = same_shop = None
        for b in _nearby(index, lat, lng):
            dist = haversine_m(lat, lng, b.lat, b.lng)
            if b.is_oem_dealer and b.dealer_group == group and dist <= SAME_BRANCH_M:
                if same_branch is None or dist < same_branch[0]:
                    same_branch = (dist, b)
            elif not b.is_oem_dealer and dist <= SAME_SHOP_M \
                    and name_similarity(name, b.name) >= MIN_NAME_SIMILARITY:
                if same_shop is None or dist < same_shop[0]:
                    same_shop = (dist, b)

        if same_branch is not None:
            b = same_branch[1]
            imported = b.owner_user_id is None
            if imported:
                b.name, b.normalized_name = name[:255], normalize_name(name)
                b.lat, b.lng = lat, lng
            _fill(b, rec, overwrite=imported)
            report.updated += 1
        elif same_shop is not None:
            _fill(same_shop[1], rec, overwrite=False)
            report.merged += 1
        else:
            b = Business(name=name[:255], normalized_name=normalize_name(name),
                         category=BusinessCategory.TRUCK_TRAILER, lat=lat, lng=lng,
                         is_published=True)
            _fill(b, rec, overwrite=True)
            db.add(b)
            index.setdefault(_cell(lat, lng), []).append(b)
            report.added += 1
    db.flush()
    return report

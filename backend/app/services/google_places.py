"""Google Places (API New) enrichment.

Fills businesses.google_rating / google_rating_count / google_place_url /
google_place_id from licensed Places Text Search data. Conservative matching:
a candidate is accepted only when it is geographically close to our stored
coordinates AND its name is similar enough; otherwise fields stay empty.

Compliance notes:
- Place IDs may be cached indefinitely (Google Maps Platform ToS); rating data
  is stored with google_synced_at and must be refreshed periodically — run the
  job with --stale-days 30 on a schedule.
- Place Photos are intentionally NOT downloaded or stored: Google's policy
  forbids caching photo content.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable, Protocol

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.importer.normalize import haversine_m, normalize_name
from app.models import Business, BusinessCategory, utcnow

SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
# Free, no-billing fallback geocoder (OpenStreetMap). Usage policy: a real
# User-Agent, <=1 req/s, no bulk — fine for an interactive, cached search box.
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_UA = "YourFleet/1.0 (truck-repair marketplace geocoding)"

# Cache geocoded addresses in-process: a search hits /search and /search/map,
# so the same address would otherwise be geocoded twice per query. Results are
# stable, so a bounded TTL cache is plenty.
_GEOCODE_TTL_S = 3600.0
_GEOCODE_MAX = 512
_geocode_cache: dict[str, tuple[tuple[float, float] | None, float]] = {}

# Building/unit designators that free geocoders (esp. Nominatim) choke on.
_UNIT_RE = re.compile(
    r"\b(?:bldg|building|ste|suite|apt|apartment|unit|rm|room|fl|floor|lot|trlr|#)\.?\s*\w*",
    re.IGNORECASE,
)


def _address_variants(query: str) -> list[str]:
    """Progressively simpler forms of an address, most specific first.

    A strict geocoder returns nothing for "123 Main St Bldg C, Town, ST 00000",
    so we also try it without the unit ("123 Main St, Town, ST 00000") and, as a
    backstop, the locality tail ("Town, ST 00000") — still useful for centering
    the map and searching the surrounding area.
    """
    out: list[str] = []

    def add(s: str) -> None:
        s = re.sub(r"\s{2,}", " ", s).replace(" ,", ",").strip().strip(",").strip()
        if s and s.lower() not in {x.lower() for x in out}:
            out.append(s)

    add(query)
    add(_UNIT_RE.sub("", query))
    if "," in query:
        add(query.split(",", 1)[1])
    return out


def _geocode_via_geocoding_api(query: str, key: str, timeout: float) -> tuple[float, float] | None:
    """Google Geocoding API — precise, but a separate product that must be
    enabled on the key. Returns None on any non-OK response."""
    resp = httpx.get(GEOCODE_URL, timeout=timeout, params={
        "address": query, "key": key, "region": "us", "components": "country:US",
    })
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") == "OK":
        loc = data["results"][0]["geometry"]["location"]
        return (float(loc["lat"]), float(loc["lng"]))
    return None


def _geocode_via_nominatim(query: str, key: str, timeout: float) -> tuple[float, float] | None:
    """Free OpenStreetMap geocoder — no key, no billing. US-only. Last resort
    so the address search works even when the Google project has no billing."""
    resp = httpx.get(NOMINATIM_URL, timeout=timeout,
                     headers={"User-Agent": NOMINATIM_UA},
                     params={"q": query, "format": "json", "limit": 1,
                             "countrycodes": "us"})
    resp.raise_for_status()
    arr = resp.json()
    if arr:
        return (float(arr[0]["lat"]), float(arr[0]["lon"]))
    return None


def _geocode_via_places(query: str, key: str, timeout: float) -> tuple[float, float] | None:
    """Fallback via Places Text Search (same API used for enrichment, so it's
    already enabled). Good enough to center the map and search a radius."""
    resp = httpx.post(SEARCH_URL, timeout=timeout, headers={
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": "places.location",
        "Content-Type": "application/json",
    }, json={"textQuery": query, "pageSize": 1, "languageCode": "en",
             "regionCode": "US"})
    resp.raise_for_status()
    places = resp.json().get("places", [])
    if places:
        loc = places[0].get("location") or {}
        if "latitude" in loc and "longitude" in loc:
            return (float(loc["latitude"]), float(loc["longitude"]))
    return None


def geocode_address(query: str, *, timeout: float = 6.0) -> tuple[float, float] | None:
    """Resolve a free-text US address/place to (lat, lng) via Google.

    Tries the Geocoding API (precise), then falls back to Places Text Search
    (always enabled on our key). Returns None when no key is configured, both
    requests fail, or Google finds nothing — callers treat None as "couldn't
    locate" and fall back to a plain name search.
    """
    norm = " ".join(query.lower().split())
    if not norm:
        return None
    hit = _geocode_cache.get(norm)
    if hit is not None and hit[1] > time.monotonic():
        return hit[0]
    key = get_settings().google_places_api_key
    # Google first (precise) when the project has billing; OpenStreetMap always
    # last so an address still resolves with no key / no billing.
    attempts = []
    if key:
        attempts += [_geocode_via_geocoding_api, _geocode_via_places]
    attempts.append(_geocode_via_nominatim)
    # Try progressively simpler address forms so a messy street line (unit,
    # building) still resolves — each form against every geocoder, first wins.
    result: tuple[float, float] | None = None
    for variant in _address_variants(query):
        for attempt in attempts:
            try:
                result = attempt(variant, key or "", timeout)
            except Exception:  # noqa: BLE001 - best-effort; try the next source
                result = None
            if result is not None:
                break
        if result is not None:
            break
    if len(_geocode_cache) >= _GEOCODE_MAX:
        _geocode_cache.clear()
    _geocode_cache[norm] = (result, time.monotonic() + _GEOCODE_TTL_S)
    return result
FIELD_MASK = (
    "places.id,places.rating,places.userRatingCount,"
    "places.googleMapsUri,places.displayName,places.location,"
    "places.primaryType,places.primaryTypeDisplayName,places.photos"
)

# Google primaryType -> our coarse category, used to sharpen search filters.
# Only unambiguous types: Google tags many heavy-truck shops with the generic
# car_repair/auto_repair types, so those must NOT reclassify anything.
TYPE_TO_CATEGORY = {
    "tire_shop": "tire",
    "towing_service": "towing",
    "truck_repair_shop": "truck_trailer",
    "trailer_repair_shop": "truck_trailer",
}

# Opening hours are an Enterprise-tier field: requesting them raises the price of
# every search call, so they are only asked for when a run opts in (--hours).
HOURS_FIELD = ",places.regularOpeningHours.periods"

_GOOGLE_DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def hours_from_google(periods: list[dict] | None) -> dict | None:
    """Google `regularOpeningHours.periods` -> our {"mon": [["07:00","19:00"]]}.

    A period with no close is "open 24 hours"; one that runs past midnight is
    split at midnight so each day only lists its own hours. None when Google
    gave nothing usable — unknown hours are never shown as open.
    """
    if not periods:
        return None
    out: dict[str, list[list[str]]] = {}

    def add(day: int, start: str, end: str) -> None:
        if start != end:
            out.setdefault(_GOOGLE_DAYS[day % 7], []).append([start, end])

    for p in periods:
        o, c = p.get("open") or {}, p.get("close")
        if "day" not in o:
            continue
        start = f"{o.get('hour', 0):02d}:{o.get('minute', 0):02d}"
        if not c:  # always open
            for d in range(7):
                add(d, "00:00", "24:00")
            continue
        end = f"{c.get('hour', 0):02d}:{c.get('minute', 0):02d}"
        days = (c.get("day", o["day"]) - o["day"]) % 7
        if days == 0 and end > start:
            add(o["day"], start, end)
        else:  # wraps past midnight (possibly several days)
            add(o["day"], start, "24:00")
            for d in range(1, max(days, 1)):
                add(o["day"] + d, "00:00", "24:00")
            add(o["day"] + max(days, 1), "00:00", end)
    for spans in out.values():
        spans.sort()
    return out or None


MAX_MATCH_DISTANCE_M = 400.0
MIN_NAME_SIMILARITY = 0.45


@dataclass
class Candidate:
    place_id: str
    name: str
    lat: float
    lng: float
    rating: float | None
    rating_count: int | None
    maps_uri: str | None
    primary_type: str | None = None        # snake_case key, e.g. tire_shop
    primary_type_label: str | None = None  # display name, e.g. "Tire shop"
    photo_name: str | None = None          # Places photo resource name
    hours: dict | None = None              # only when the run asked for hours


SearchFn = Callable[[str, float, float], list[Candidate]]


class _Clock(Protocol):
    def __call__(self) -> float: ...


def name_similarity(a: str, b: str) -> float:
    """Token overlap (Jaccard) on normalized names; 0..1."""
    ta, tb = set(normalize_name(a).split()), set(normalize_name(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def pick_candidate(
    business_name: str, lat: float, lng: float, candidates: list[Candidate]
) -> Candidate | None:
    """Best candidate that is both nearby and plausibly the same business."""
    best: tuple[float, Candidate] | None = None
    for c in candidates:
        dist = haversine_m(lat, lng, c.lat, c.lng)
        if dist > MAX_MATCH_DISTANCE_M:
            continue
        sim = name_similarity(business_name, c.name)
        if sim < MIN_NAME_SIMILARITY:
            continue
        score = sim - dist / 10_000.0  # similarity first, distance tiebreak
        if best is None or score > best[0]:
            best = (score, c)
    return best[1] if best else None


def http_search_factory(api_key: str, qps: float = 5.0, with_hours: bool = False) -> SearchFn:
    """Real Places Text Search with QPS throttling and backoff on 429/5xx."""
    field_mask = FIELD_MASK + (HOURS_FIELD if with_hours else "")
    client = httpx.Client(timeout=20)
    min_interval = 1.0 / max(qps, 0.1)
    last_call = 0.0

    def search(text_query: str, lat: float, lng: float) -> list[Candidate]:
        nonlocal last_call
        for attempt in range(4):
            wait = min_interval - (time.monotonic() - last_call)
            if wait > 0:
                time.sleep(wait)
            last_call = time.monotonic()
            resp = client.post(
                SEARCH_URL,
                headers={
                    "X-Goog-Api-Key": api_key,
                    "X-Goog-FieldMask": field_mask,
                    "Content-Type": "application/json",
                },
                json={
                    "textQuery": text_query,
                    "pageSize": 5,
                    "languageCode": "en",
                    "locationBias": {
                        "circle": {
                            "center": {"latitude": lat, "longitude": lng},
                            "radius": 500.0,
                        }
                    },
                },
            )
            if resp.status_code in (429, 500, 502, 503):
                time.sleep(2**attempt)
                continue
            resp.raise_for_status()
            out = []
            for p in resp.json().get("places", []):
                loc = p.get("location") or {}
                if "latitude" not in loc:
                    continue
                out.append(Candidate(
                    place_id=p.get("id", ""),
                    name=(p.get("displayName") or {}).get("text", ""),
                    lat=loc["latitude"],
                    lng=loc["longitude"],
                    rating=p.get("rating"),
                    rating_count=p.get("userRatingCount"),
                    maps_uri=p.get("googleMapsUri"),
                    primary_type=p.get("primaryType"),
                    primary_type_label=(p.get("primaryTypeDisplayName") or {}).get("text"),
                    photo_name=((p.get("photos") or [{}])[0] or {}).get("name"),
                    hours=hours_from_google((p.get("regularOpeningHours") or {}).get("periods")),
                ))
            return out
        raise RuntimeError("Places API kept rate-limiting after retries")

    return search


@dataclass
class EnrichReport:
    processed: int = 0
    matched: int = 0
    no_match: int = 0
    errors: int = 0
    error_samples: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "processed": self.processed,
            "matched": self.matched,
            "no_match": self.no_match,
            "errors": self.errors,
            "error_samples": self.error_samples[:10],
        }


def enrich_businesses(
    db: Session,
    search_fn: SearchFn,
    *,
    limit: int | None = None,
    stale_days: int = 30,
    dry_run: bool = False,
    oem_only: bool = False,
) -> EnrichReport:
    """Enrich published businesses whose Google data is missing or stale.

    Resumable by design: each processed row gets google_synced_at set (match
    or not), so interrupted runs continue where they left off.
    """
    report = EnrichReport()
    cutoff = utcnow() - timedelta(days=stale_days)
    q = (
        select(Business)
        .where(Business.is_published)
        .where(or_(Business.google_synced_at.is_(None), Business.google_synced_at < cutoff))
        .order_by(Business.google_synced_at.asc().nulls_first(), Business.created_at)
    )
    if oem_only:
        q = q.where(Business.is_oem_dealer.is_(True))
    if limit:
        q = q.limit(limit)
    businesses = db.execute(q).scalars().all()

    for i, b in enumerate(businesses, 1):
        report.processed += 1
        query_text = f"{b.name}, {b.address_raw}" if b.address_raw else b.name
        try:
            candidates = search_fn(query_text, b.lat, b.lng)
        except Exception as e:  # noqa: BLE001 - keep the batch going
            report.errors += 1
            report.error_samples.append(f"{b.name}: {e}")
            if report.errors >= 25:
                report.error_samples.append("aborting: too many consecutive API errors")
                break
            continue

        match = pick_candidate(b.name, b.lat, b.lng, candidates)
        if match:
            b.google_place_id = match.place_id
            b.google_rating = match.rating
            b.google_rating_count = match.rating_count
            b.google_place_url = match.maps_uri
            if match.primary_type_label:
                b.google_primary_type = match.primary_type_label[:64]
            b.google_photo_name = match.photo_name[:512] if match.photo_name else None
            # Google's hours fill a gap only; hours a shop owner entered stay.
            if match.hours and (not b.hours or b.owner_user_id is None):
                b.hours = match.hours
            mapped = TYPE_TO_CATEGORY.get(match.primary_type or "")
            if mapped and b.category.value != mapped:
                b.category = BusinessCategory(mapped)
            report.matched += 1
        else:
            report.no_match += 1
        b.google_synced_at = utcnow()

        if not dry_run and i % 100 == 0:
            db.commit()

    if dry_run:
        db.rollback()
    else:
        db.commit()
    return report


def make_default_search_fn(qps: float = 5.0, with_hours: bool = False) -> SearchFn:
    key = get_settings().google_places_api_key
    if not key:
        raise RuntimeError(
            "GOOGLE_PLACES_API_KEY is not set. Add it to backend/.env to enable "
            "Google enrichment; nothing is fetched or invented without it."
        )
    return http_search_factory(key, qps=qps, with_hours=with_hours)

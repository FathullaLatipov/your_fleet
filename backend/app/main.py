from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from app.api import (
    admin, auth, bookings, businesses, claims, fleet, fleet_assets,
    fleet_finance, fleet_import, fleet_ops, fleet_reports, fleet_telematics,
    integrations, inventory, me, offers, reviews, shop_calls_internal, telegram,
    tg, work_orders,
)
from app.config import get_settings

app = FastAPI(
    title="YourFleet API",
    description="Truck repair marketplace: directory, verified partner offers, bookings.",
    version="0.1.0",
)

settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# The API sits behind a long proxy hop (Vercel edge -> VPS); the map payload
# alone is ~560 KB of JSON, so compress before it leaves the box.
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Public, user-independent reads that the CDN and browser may cache briefly.
# Business detail is deliberately absent: every view bumps its views_count.
# Search is deliberately NOT cached: a stale/empty snapshot stranded on a CDN
# edge made the shop finder show "No shops found" while the directory was full,
# so search results must always come fresh from the origin.
PUBLIC_CACHEABLE = {"/api/services", "/api/stats/public"}
PUBLIC_CACHE_CONTROL = "public, max-age=60, s-maxage=120, stale-while-revalidate=600"


@app.middleware("http")
async def public_cache_headers(request: Request, call_next):
    response = await call_next(request)
    # Defense in depth for user-uploaded media: never let a browser sniff a
    # stored file into active content (uploads are validated to be raster
    # images, but nosniff closes the MIME-confusion gap regardless).
    if request.url.path.startswith("/media/"):
        response.headers["X-Content-Type-Options"] = "nosniff"
    if (request.method == "GET" and request.url.path in PUBLIC_CACHEABLE
            and response.status_code == 200 and "cache-control" not in response.headers):
        response.headers["Cache-Control"] = PUBLIC_CACHE_CONTROL
        # These reads are anonymous and identical for everyone, so the shared
        # CDN cache must key on encoding only. CORSMiddleware adds "Vary: Origin"
        # (it echoes the Origin for credentialed CORS); combined with a public,
        # cacheable body that fragments the cache per-Origin across edges and can
        # strand a bad/empty snapshot for one region. Pin Vary to encoding.
        response.headers["Vary"] = "Accept-Encoding"
    return response

for router in (auth.router, businesses.router, claims.router, offers.router,
               bookings.router, reviews.router, me.router, fleet.router,
               fleet_assets.router, fleet_finance.router, fleet_ops.router,
               fleet_reports.router, fleet_import.router, fleet_telematics.router,
               work_orders.router, inventory.router, integrations.router,
               telegram.router, tg.router, admin.router,
               shop_calls_internal.router):
    app.include_router(router)

_media = Path(settings.media_dir)
_media.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=_media), name="media")


@app.get("/api/health")
def health():
    return {"status": "ok"}

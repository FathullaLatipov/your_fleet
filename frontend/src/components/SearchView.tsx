"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useState } from "react";

import { TrustBadges } from "@/components/badges";
import { Loader } from "@/components/Loader";
import { ShopImage } from "@/components/ShopImage";
import { amenityLabel, AMENITY_ICONS, sortAmenities } from "@/lib/amenities";
import { api } from "@/lib/api";
import { openStatus } from "@/lib/hours";
import { CATEGORY_LABELS, fmtUsd, type MapPoint, type SearchResponse } from "@/lib/types";

const MapView = dynamic(() => import("@/components/MapView"), {
  ssr: false,
  loading: () => <div className="flex h-full items-center justify-center text-faint">Loading map…</div>,
});

interface Facets {
  partners: number;
  verified: number;
  mobile: number;
  emergency: number;
  with_hours: number;
  with_prices: number;
  with_offers: number;
}

// Each chip appears only when the platform has shops it can match,
// so filters never lead to a guaranteed-empty result.
// Google-type facet shown as a centered segmented control in the toolbar.
const BIZ_TYPES: [key: string, label: string][] = [
  ["dealership", "Dealerships"],
  ["truck_stop", "Truck stops"],
  ["oem", "OEM parts"],
];

// Makes shown as a second row once "OEM parts" is picked.
/* Makes are filtered as families: sister brands share dealers and parts counters. */
const OEM_FAMILIES = ["Freightliner,Western Star", "Volvo,Mack", "Kenworth,Peterbilt", "International"];

const CHIP_FILTERS: [key: string, label: string, facet: keyof Facets][] = [
  ["partners", "Partners", "partners"],
  ["offers", "With offers", "with_offers"],
  ["verified", "Verified", "verified"],
  ["mobile", "Mobile service", "mobile"],
  ["emergency", "Emergency", "emergency"],
  ["open", "Open now", "with_hours"],
];

function SearchPageInner({ heightClass = "h-[calc(100vh-3.5rem)]" }: { heightClass?: string }) {
  const basePath = usePathname();
  const params = useSearchParams();
  const router = useRouter();

  const [location, setLocation] = useState(params.get("location") ?? "");
  const [data, setData] = useState<SearchResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [showMap, setShowMap] = useState(false); // mobile toggle
  const [facets, setFacets] = useState<Facets | null>(null);
  const [mapItems, setMapItems] = useState<MapPoint[]>([]);

  // Shop-picker mode: /search?assign_wo=<id>&wo=<number> assigns the chosen
  // shop to that work order instead of just browsing.
  const assignWo = params.get("assign_wo");
  const woNumber = params.get("wo");
  const [assigning, setAssigning] = useState("");
  const [assignError, setAssignError] = useState<string | null>(null);
  const assignQuery = assignWo
    ? `?assign_wo=${assignWo}${woNumber ? `&wo=${woNumber}` : ""}`
    : "";

  const assignShop = useCallback(async (businessId: string) => {
    if (!assignWo) return;
    setAssigning(businessId);
    setAssignError(null);
    try {
      await api(`/api/fleet/work-orders/${assignWo}/assign-shop`, {
        method: "POST",
        body: { business_id: businessId },
      });
      router.push(`/work-orders/${assignWo}`);
    } catch (e) {
      setAssignError(e instanceof Error ? e.message : "Couldn't assign the shop");
      setAssigning("");
    }
  }, [assignWo, router]);

  useEffect(() => {
    api<{ facets: Facets }>("/api/stats/public")
      .then((d) => setFacets(d.facets))
      .catch(() => setFacets(null));
  }, []);

  const lat = params.get("lat");
  const lng = params.get("lng");
  const category = params.get("category") ?? "";
  const bizType = params.get("biz_type") ?? "";
  const oemBrand = bizType === "oem" ? (params.get("oem_brand") ?? "") : "";
  const radius = params.get("radius") ?? "50";
  const sort = params.get("sort") ?? "distance";
  const page = Math.max(1, Number(params.get("page") ?? "1"));
  const PAGE_SIZE = 25;
  const flag = (k: string) => params.get(k) === "1";

  const setParam = useCallback(
    (updates: Record<string, string | null>) => {
      const next = new URLSearchParams(params.toString());
      for (const [k, v] of Object.entries(updates)) {
        if (v === null || v === "") next.delete(k);
        else next.set(k, v);
      }
      if (!("page" in updates)) next.delete("page");
      router.replace(`${basePath}?${next.toString()}`);
    },
    [params, router],
  );

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    api<SearchResponse>("/api/search", {
      params: {
        lat: lat ?? undefined,
        lng: lng ?? undefined,
        location: !lat ? (params.get("location") ?? undefined) : undefined,
        radius_miles: radius,
        category: category || undefined,
        service: params.get("service") ?? undefined,
        biz_type: bizType || undefined,
        oem_brand: oemBrand || undefined,
        partner_only: flag("partners"),
        has_offer: flag("offers"),
        verified_only: flag("verified"),
        mobile_only: flag("mobile"),
        emergency_only: flag("emergency"),
        open_now: flag("open"),
        sort,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    })
      .then((d) => {
        if (!cancelled) setData(d);
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : "Search failed");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    // The map gets EVERY match (not just the current page) via a slim endpoint.
    api<{ items: MapPoint[] }>("/api/search/map", {
      params: {
        lat: lat ?? undefined,
        lng: lng ?? undefined,
        location: !lat ? (params.get("location") ?? undefined) : undefined,
        radius_miles: radius,
        category: category || undefined,
        service: params.get("service") ?? undefined,
        biz_type: bizType || undefined,
        oem_brand: oemBrand || undefined,
        partner_only: flag("partners"),
        has_offer: flag("offers"),
        verified_only: flag("verified"),
        mobile_only: flag("mobile"),
        emergency_only: flag("emergency"),
        open_now: flag("open"),
      },
    })
      .then((d) => {
        if (!cancelled) setMapItems(d.items);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params]);

  function submitLocation(e: React.FormEvent) {
    e.preventDefault();
    setParam({ location: location.trim() || null, lat: null, lng: null });
  }

  function useMyLocation() {
    navigator.geolocation?.getCurrentPosition(
      (pos) =>
        setParam({
          lat: pos.coords.latitude.toFixed(5),
          lng: pos.coords.longitude.toFixed(5),
          location: null,
        }),
      () => setError("Location was blocked. Enter a city or ZIP instead."),
      { timeout: 10000 },
    );
  }

  const hasPoint = Boolean((lat && lng) || data?.resolved_location);
  // Where the map should recenter: the geocoded/resolved point, else "Near me".
  const center = data?.resolved_location
    ?? (lat && lng ? { lat: Number(lat), lng: Number(lng) } : null);
  const items = data?.items ?? [];
  const totalPages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;

  return (
    <div className={`mx-auto flex ${heightClass} max-w-[1600px] flex-col`}>
      {/* Shop-picker banner */}
      {assignWo && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-pine/30 bg-pine-wash px-4 py-2.5">
          <p className="text-sm font-semibold text-pine">
            Choosing a shop for {woNumber ? `WO-${woNumber}` : "your work order"} — hit
            &quot;Assign&quot; on a shop (list, map pin, or its profile).
          </p>
          {assignError && <p className="text-sm font-medium text-danger">{assignError}</p>}
          <Link href={`/work-orders/${assignWo}`}
                className="ml-auto text-sm font-semibold text-steel hover:text-ink">
            Cancel ✕
          </Link>
        </div>
      )}
      {/* Toolbar */}
      <div className="border-b border-line bg-panel px-4 py-3">
        <form onSubmit={submitLocation} className="flex flex-wrap items-center gap-2">
          <input
            className="field !w-64"
            placeholder="City, ZIP, shop or service"
            value={location}
            onChange={(e) => setLocation(e.target.value)}
            aria-label="Search by city, ZIP, shop name or service"
          />
          <button type="submit" className="btn !py-2">Search</button>
          <button type="button" onClick={useMyLocation} className="btn-quiet !py-2">
            Near me
          </button>
          <select
            className="field !w-44"
            value={category}
            onChange={(e) => setParam({ category: e.target.value || null })}
            aria-label="Service category"
          >
            <option value="">All categories</option>
            {Object.entries(CATEGORY_LABELS).map(([slug, name]) => (
              <option key={slug} value={slug}>{name}</option>
            ))}
          </select>
          {hasPoint && (
            <select
              className="field !w-34"
              value={radius}
              onChange={(e) => setParam({ radius: e.target.value })}
              aria-label="Search radius"
            >
              {[25, 50, 100, 200, 300].map((r) => (
                <option key={r} value={r}>within {r} mi</option>
              ))}
            </select>
          )}
          <select
            className="field !w-44 ml-auto"
            value={sort}
            onChange={(e) => setParam({ sort: e.target.value })}
            aria-label="Sort order"
          >
            {hasPoint && <option value="distance">Nearest first</option>}
            <option value="rating">Highest rated</option>
            {(facets?.with_prices ?? 0) > 0 && <option value="price">Lowest price first</option>}
          </select>
        </form>
        {(() => {
          const visible = CHIP_FILTERS.filter(
            ([key, , facet]) => flag(key) || (facets?.[facet] ?? 0) > 0,
          );
          if (visible.length === 0) return null;
          return (
            <div className="mt-2.5 flex flex-wrap gap-2" role="group" aria-label="Filters">
              {visible.map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className="chip"
                  data-on={flag(key)}
                  aria-pressed={flag(key)}
                  onClick={() => setParam({ [key]: flag(key) ? null : "1" })}
                >
                  {flag(key) && <span aria-hidden>✓</span>}
                  {label}
                </button>
              ))}
            </div>
          );
        })()}
        {/* Browse-by-type: a clear, separate row at the bottom of the toolbar. */}
        <div className="mt-3 flex flex-wrap items-center gap-2.5 border-t border-line/70 pt-3">
          <span className="text-xs font-semibold uppercase tracking-wide text-faint">Browse</span>
          <div className="segmented" role="group" aria-label="Business type">
            <button
              type="button"
              data-on={!bizType}
              aria-pressed={!bizType}
              onClick={() => setParam({ biz_type: null, oem_brand: null })}
            >
              All
            </button>
            {BIZ_TYPES.map(([key, label]) => (
              <button
                key={key}
                type="button"
                data-on={bizType === key}
                aria-pressed={bizType === key}
                onClick={() => setParam({ biz_type: key, oem_brand: null })}
              >
                {label}
              </button>
            ))}
          </div>
          {bizType === "oem" && (
            <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Truck make">
              {["", ...OEM_FAMILIES].map((brand) => (
                <button
                  key={brand || "all"}
                  type="button"
                  aria-pressed={oemBrand === brand}
                  onClick={() => setParam({ oem_brand: brand || null })}
                  className={`rounded-full border px-2.5 py-1 text-xs font-semibold transition-colors ${
                    oemBrand === brand
                      ? "border-pine bg-pine text-white"
                      : "border-line bg-panel text-steel hover:text-ink"
                  }`}
                >
                  {brand.replace(/,/g, " / ") || "All makes"}
                </button>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Mobile map/list toggle */}
      <div className="flex border-b border-line bg-panel lg:hidden">
        {(["List", "Map"] as const).map((label) => (
          <button
            key={label}
            className={`flex-1 py-2 text-sm font-semibold ${
              (label === "Map") === showMap ? "border-b-2 border-pine text-pine" : "text-steel"
            }`}
            onClick={() => setShowMap(label === "Map")}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="flex min-h-0 flex-1">
        {/* Results list */}
        <div
          className={`min-h-0 flex-1 overflow-y-auto bg-mist lg:w-[420px] lg:max-w-[420px] lg:flex-none lg:border-r lg:border-line ${showMap ? "hidden lg:block" : ""}`}
        >
          {loading ? (
            <Loader label="Searching" className="min-h-[30vh]" />
          ) : error ? (
            <div className="p-6">
              <p className="font-semibold text-danger">{error}</p>
              <p className="mt-1 text-sm text-steel">Check the location spelling, or widen the radius.</p>
            </div>
          ) : items.length === 0 ? (
            <div className="p-6">
              {bizType === "oem" ? (
                <>
                  <p className="display text-lg font-semibold">
                    No {oemBrand ? `${oemBrand.replace(/,/g, " / ")} ` : "OEM "}dealers in this area.
                  </p>
                  <p className="mt-1 text-sm text-steel">
                    Try a wider radius or a nearby city{oemBrand ? ", or pick another make" : ""}.
                    Switch back to <strong>All</strong> to see every shop.
                  </p>
                </>
              ) : bizType === "truck_stop" ? (
                <>
                  <p className="display text-lg font-semibold">No truck stops in this area.</p>
                  <p className="mt-1 text-sm text-steel">
                    Try a wider radius or a nearby city — our truck-stop network covers the
                    interstate corridors. Switch back to <strong>All</strong> to see every shop.
                  </p>
                </>
              ) : (
                <>
                  <p className="display text-lg font-semibold">No shops found here.</p>
                  <p className="mt-1 text-sm text-steel">
                    Try a wider radius, a nearby city, or clear a filter — &quot;Open now&quot; and
                    &quot;Mobile service&quot; only match shops that have verified those details.
                  </p>
                </>
              )}
            </div>
          ) : (
            <div className="space-y-2 p-2.5">
              <p className="px-1 text-sm text-steel">
                {data!.total.toLocaleString()} shop{data!.total === 1 ? "" : "s"} found
                {data!.resolved_query && (
                  <span className="ml-1.5 text-xs text-faint">
                    {data!.resolved_query.mode === "area" && <>near &quot;{data!.resolved_query.label}&quot;</>}
                    {data!.resolved_query.mode === "state" && <>across {data!.resolved_query.label}</>}
                    {data!.resolved_query.mode === "category" && (
                      <>in {CATEGORY_LABELS[data!.resolved_query.label] ?? data!.resolved_query.label}</>
                    )}
                    {data!.resolved_query.mode === "text" && (
                      <>matching &quot;{data!.resolved_query.label}&quot; by name, type or service</>
                    )}
                  </span>
                )}
              </p>
              {items.map((b) => {
                const status = openStatus(b.hours);
                const rating = b.rating_count > 0 ? b.rating_avg : b.google_rating;
                const ratingCount = b.rating_count > 0 ? b.rating_count : b.google_rating_count;
                const onGoogle = b.rating_count === 0 && b.google_rating != null;
                // Only render the badges row when it would hold something, so the
                // many plain directory listings stay a tidy two-line card.
                const hasBadges =
                  !!assignWo || b.partner_status === "active" || b.is_verified ||
                  b.is_claimed || b.is_mobile_service || b.accepts_emergency ||
                  b.price_from_cents != null;
                return (
                  <Link
                    key={b.id}
                    href={`/business/${b.id}${assignQuery}`}
                    className="shop-card flex items-center gap-2.5 !p-2"
                    data-active={b.id === activeId}
                    onMouseEnter={() => setActiveId(b.id)}
                  >
                    <ShopImage
                      businessId={b.id}
                      name={b.name}
                      category={b.category}
                      photoPath={b.photo_path}
                      hasGooglePhoto={b.has_google_photo}
                      width={144}
                      className="h-14 w-[72px] shrink-0 self-center rounded-lg"
                    />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-baseline justify-between gap-2">
                        <h3 className="display truncate text-[15px] font-semibold leading-tight">{b.name}</h3>
                        {b.distance_miles != null && (
                          <span className="shrink-0 text-xs font-semibold text-steel">
                            {b.distance_miles} mi
                          </span>
                        )}
                      </div>
                      {/* One tidy line: rating · city. No verbose Google type. */}
                      <div className="mt-0.5 flex min-w-0 items-center gap-x-1.5 overflow-hidden whitespace-nowrap text-[13px] text-steel">
                        {rating != null ? (
                          <span className="shrink-0">
                            <span className="font-semibold text-amber-ink">{rating.toFixed(1)}★</span>
                            {onGoogle && <span className="text-faint"> Google</span>}
                            {ratingCount != null && ratingCount > 0 && (
                              <span className="text-faint"> ({ratingCount.toLocaleString()})</span>
                            )}
                          </span>
                        ) : (
                          <span className="shrink-0 text-faint">No reviews</span>
                        )}
                        {b.city && (
                          <>
                            <span className="text-line">·</span>
                            <span className="truncate">{b.city}, {b.state}</span>
                          </>
                        )}
                      </div>
                      {status.kind !== "unknown" && (
                        <p className={`mt-0.5 text-xs font-medium ${status.kind === "open" ? "text-pine" : "text-danger"}`}>
                          {status.label}
                        </p>
                      )}
                      {b.is_oem_dealer && b.oem_brands && b.oem_brands.length > 0 && (
                        <div className="mt-1 flex flex-wrap gap-1">
                          {b.oem_brands.map((brand) => (
                            <span
                              key={brand}
                              className="rounded bg-pine-wash px-1.5 py-0.5 text-[11px] font-semibold text-pine"
                            >
                              {brand}
                            </span>
                          ))}
                          <span className="rounded bg-mist px-1.5 py-0.5 text-[11px] font-medium text-steel">
                            OEM parts
                          </span>
                        </div>
                      )}
                      {b.amenities && b.amenities.length > 0 && (
                        <div className="mt-1 flex flex-wrap gap-1">
                          {sortAmenities(b.amenities).map((a) => (
                            <span
                              key={a}
                              className="inline-flex items-center gap-0.5 rounded bg-mist px-1.5 py-0.5 text-[11px] font-medium text-steel"
                            >
                              <span aria-hidden>{AMENITY_ICONS[a] ?? "•"}</span>
                              {amenityLabel(a)}
                            </span>
                          ))}
                        </div>
                      )}
                      {hasBadges && (
                        <div className="mt-1 flex flex-wrap items-center gap-1.5">
                          {assignWo && (
                            <button
                              className="btn !px-3 !py-0.5 !text-xs"
                              disabled={assigning !== ""}
                              onClick={(e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                void assignShop(b.id);
                              }}
                            >
                              {assigning === b.id ? "Assigning…" : "Assign"}
                            </button>
                          )}
                          <TrustBadges b={b} compact />
                          {b.is_mobile_service && (
                            <span className="rounded bg-pine-wash px-1.5 py-0.5 text-[11px] font-medium text-pine">Mobile</span>
                          )}
                          {b.accepts_emergency && (
                            <span className="rounded bg-danger-wash px-1.5 py-0.5 text-[11px] font-medium text-danger">Emergency</span>
                          )}
                          {b.price_from_cents != null && (
                            <span className="ml-auto text-[13px] font-semibold text-ink">
                              from {fmtUsd(b.price_from_cents)}
                            </span>
                          )}
                        </div>
                      )}
                    </div>
                  </Link>
                );
              })}
              {totalPages > 1 && (
                <div className="flex items-center justify-between px-1 py-2">
                  <button className="btn-quiet" disabled={page <= 1}
                          onClick={() => setParam({ page: String(page - 1) })}>
                    Previous
                  </button>
                  <span className="text-sm text-steel">Page {page} of {totalPages}</span>
                  <button className="btn-quiet" disabled={page >= totalPages}
                          onClick={() => setParam({ page: String(page + 1) })}>
                    Next
                  </button>
                </div>
              )}
            </div>
          )}
        </div>

        {/* Map */}
        <div className={`relative min-h-0 flex-1 ${showMap ? "" : "hidden lg:block"}`}>
          <MapView items={mapItems.length ? mapItems : items} activeId={activeId} onSelect={setActiveId}
                   onAssign={assignWo ? (id) => void assignShop(id) : undefined}
                   profileQuery={assignQuery || undefined} center={center} />
          <div className="absolute bottom-3 left-3 z-[500] rounded-md border border-line bg-panel/95 px-3 py-2 text-xs text-steel shadow">
            <span className="mr-3 inline-flex items-center gap-1.5">
              <span className="inline-block h-2.5 w-2.5 rounded-full bg-charcoal" /> Directory
            </span>
            <span className="mr-3 inline-flex items-center gap-1.5">
              <span className="inline-block h-2.5 w-2.5 rounded-full bg-amber" /> Partner
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-2.5 w-2.5 rounded-full bg-cta" /> Partner offer
            </span>
          </div>
        </div>
      </div>
    </div>
  );
}

/* Directory search + map. Rendered on the public /search page and inside the
   fleet console at /map; filters stay on whichever path it's mounted at. */
export function SearchView({ heightClass }: { heightClass?: string }) {
  return (
    <Suspense fallback={<Loader />}>
      <SearchPageInner heightClass={heightClass} />
    </Suspense>
  );
}

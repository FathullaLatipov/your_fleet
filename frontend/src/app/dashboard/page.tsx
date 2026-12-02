"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { Loader } from "@/components/Loader";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { fmtUsd } from "@/lib/types";

/* Contract for GET /api/fleet/today. */
interface Today {
  carrier_name: string;
  fleet: { trucks: number; trailers: number };
  tiles: {
    oil_overdue: number;
    oil_due_soon: number;
    pti_unresolved: number;
    pti_major: number;
    walkarounds_missing: number;
    walkarounds_total: number;
    requests_open: number;
    docs_holding: number;
    docs_expired: number;
    docs_missing: number;
    in_shop_now: number;
    dot_due_30d: number;
    dot_expired: number;
  };
  needs_decision: Decision[];
  in_shop: InShop[];
  spend_month: {
    label: string; prior_label: string;
    maintenance_cents: number; fuel_cents: number; total_cents: number;
    prior_maintenance_cents: number; prior_fuel_cents: number; prior_total_cents: number;
  };
  coming_up: { unit: string; title: string; days_left: number; due_date: string }[];
}
interface Decision {
  id: string;
  unit: string;
  driver: string | null;
  title: string;
  detail: string;
  category: "oil" | "shop" | "documents" | "pti" | "drivers" | "fleet";
  urgent: boolean;
  action: string;
  href: string;
}
interface InShop {
  id: string;
  wo_number: number;
  unit: string;
  shop_name: string | null;
  stage: string;
  href: string;
}

const CAT_LABEL: Record<Decision["category"], string> = {
  oil: "Oil", shop: "Shop", documents: "Documents", pti: "PTI", drivers: "Drivers", fleet: "Fleet",
};
const CAT_ORDER: Decision["category"][] = ["oil", "shop", "documents", "pti", "drivers", "fleet"];

/* ---- icons (stroke, inherit color) ---------------------------------- */
type IconProps = { className?: string };
const I = {
  droplet: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><path d="M12 3s6 6.5 6 10.5A6 6 0 0 1 6 13.5C6 9.5 12 3 12 3Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /></svg>,
  gauge: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><path d="M4 15a8 8 0 1 1 16 0" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" /><path d="M12 15l4-3" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" /></svg>,
  clipboard: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><rect x="5" y="4" width="14" height="17" rx="2" stroke="currentColor" strokeWidth="1.8" /><path d="M9 4.5A1.5 1.5 0 0 1 10.5 3h3A1.5 1.5 0 0 1 15 4.5V6H9V4.5Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><path d="M9 12l2 2 4-4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" /></svg>,
  camera: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><rect x="3" y="7" width="18" height="13" rx="2.5" stroke="currentColor" strokeWidth="1.8" /><path d="M8 7l1.2-2h5.6L16 7" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><circle cx="12" cy="13.5" r="3.2" stroke="currentColor" strokeWidth="1.8" /></svg>,
  box: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><path d="M4 7.5 12 12l8-4.5M12 12v9" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /></svg>,
  doc: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><path d="M7 3h7l4 4v14a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><path d="M14 3v4h4M9 13h6M9 16.5h6" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" /></svg>,
  wrench: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><path d="M15 7a4 4 0 0 1-5 4.9L6 16l2 2 4.1-4.1A4 4 0 0 0 17 9l-2 2-2-2 2-2Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /></svg>,
  shield: (p: IconProps) => <svg viewBox="0 0 24 24" fill="none" className={p.className}><path d="M12 3l7 2.5v5c0 4.5-3 7.5-7 9-4-1.5-7-4.5-7-9v-5L12 3Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /></svg>,
};

/* Pastel icon tints, one per tile — operational "Today" board. */
type Tint = "amber" | "teal" | "grape" | "sky";
const TINT: Record<Tint, string> = {
  amber: "bg-amber-wash text-amber",
  teal: "bg-teal-wash text-teal",
  grape: "bg-grape-wash text-grape",
  sky: "bg-sky-wash text-sky",
};

function Tile({
  icon, label, value, sub, href, tint,
}: {
  icon: (p: IconProps) => React.ReactNode;
  label: string;
  value: number;
  sub?: React.ReactNode;
  href: string;
  tint: Tint;
}) {
  const Icon = icon;
  return (
    <Link
      href={href}
      className="card flex flex-col p-5 transition-[border-color,box-shadow] hover:border-pine/50 hover:shadow-(--shadow-lift)"
    >
      <span className={`flex h-9 w-9 items-center justify-center rounded-lg ${TINT[tint]}`}>
        <Icon className="h-5 w-5" />
      </span>
      <p className="display mt-4 text-3xl font-bold leading-none tabular-nums">{value}</p>
      <p className="mt-1.5 text-sm font-medium text-steel">{label}</p>
      {sub && <p className="mt-1 text-xs">{sub}</p>}
    </Link>
  );
}

function UnitChip({ unit }: { unit: string }) {
  return <span className="shrink-0 rounded bg-mist px-1.5 py-0.5 text-xs font-semibold text-steel">#{unit || "—"}</span>;
}

const CAT_ICON: Record<Decision["category"], (p: IconProps) => React.ReactNode> = {
  oil: I.droplet, shop: I.wrench, documents: I.doc, pti: I.clipboard, drivers: I.clipboard, fleet: I.box,
};

function NeedsDecision({ items }: { items: Decision[] }) {
  const [tab, setTab] = useState<"all" | Decision["category"]>("all");
  const [q, setQ] = useState("");
  const urgentCount = items.filter((i) => i.urgent).length;

  const needle = q.trim().toLowerCase();
  const shown = items.filter((i) => {
    if (tab !== "all" && i.category !== tab) return false;
    if (needle && !`${i.unit} ${i.driver ?? ""} ${i.title} ${i.detail}`.toLowerCase().includes(needle)) return false;
    return true;
  });

  return (
    <section className="card p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h3 className="flex items-center gap-2.5 text-lg font-bold">
          Needs a decision today
          <span className="rounded-full bg-mist px-2 py-0.5 text-xs font-semibold text-steel tabular-nums">{items.length}</span>
          {urgentCount > 0 && (
            <span className="rounded-full bg-danger-wash px-2 py-0.5 text-xs font-bold text-danger">{urgentCount} now</span>
          )}
        </h3>
        <label className="relative">
          <svg viewBox="0 0 24 24" fill="none" className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-faint"><circle cx="11" cy="11" r="6" stroke="currentColor" strokeWidth="1.8" /><path d="m16 16 4 4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" /></svg>
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Unit, driver or issue"
                 className="w-56 rounded-lg border border-line bg-panel py-1.5 pl-8 pr-3 text-sm text-ink placeholder:text-faint focus:border-pine focus:outline-none focus:ring-4 focus:ring-pine/15" />
        </label>
      </div>

      <div className="mt-3 flex flex-wrap gap-1.5">
        {(["all", ...CAT_ORDER] as const).map((c) => {
          const n = c === "all" ? items.length : items.filter((i) => i.category === c).length;
          return (
            <button
              key={c}
              onClick={() => setTab(c)}
              className={`rounded-full px-3 py-1 text-xs font-semibold transition-colors ${
                tab === c ? "bg-charcoal text-white" : "bg-mist text-steel hover:text-ink"
              }`}
            >
              {c === "all" ? "All" : CAT_LABEL[c]} <span className="tabular-nums opacity-70">{n}</span>
            </button>
          );
        })}
      </div>

      {shown.length === 0 ? (
        <p className="mt-6 rounded-lg border border-dashed border-line bg-mist/50 px-4 py-10 text-center text-sm text-steel">
          {items.length === 0 ? "Nothing needs a decision right now. 🎉" : "Nothing matches that filter."}
        </p>
      ) : (
        <ul className="mt-2 divide-y divide-line">
          {shown.map((d) => {
            const Icon = CAT_ICON[d.category];
            return (
              <li key={d.id} className="flex items-center gap-3 py-3">
                <div className="w-28 shrink-0">
                  <p className="truncate text-sm font-bold text-ink">{d.unit || "—"}</p>
                  {d.driver && <p className="truncate text-xs text-faint">{d.driver}</p>}
                </div>
                <span className="shrink-0 text-faint"><Icon className="h-4 w-4" /></span>
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-semibold text-ink">{d.title}</p>
                  <p className="truncate text-xs text-faint">{d.detail}</p>
                </div>
                <span className={`shrink-0 text-right text-xs font-semibold ${d.urgent ? "text-danger" : "text-faint"}`}>
                  {d.urgent ? "Now" : "Today"}
                </span>
                <Link
                  href={d.href}
                  className="shrink-0 rounded-lg border border-line px-2.5 py-1.5 text-xs font-semibold text-ink transition-colors hover:border-pine/60 hover:text-pine"
                >
                  {d.action}
                </Link>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

function DashboardInner() {
  const { user } = useAuth();
  const [data, setData] = useState<Today | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    api<Today>("/api/fleet/today")
      .then(setData)
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load"));
  }, []);
  useEffect(() => { if (user) load(); }, [user, load]);

  if (error) {
    return (
      <div className="mx-auto max-w-6xl px-4 py-6 sm:px-6">
        <div className="card p-6">
          <p className="font-semibold">Couldn&apos;t load today&apos;s board.</p>
          <p className="mt-1 text-sm text-steel">The service didn&apos;t respond. Your trucks and repairs are still in the sidebar.</p>
          <button className="btn-quiet mt-4 !py-2 text-sm" onClick={load}>Try again</button>
        </div>
      </div>
    );
  }
  if (!data) return <Loader />;

  const t = data.tiles;
  // Walk-around videos are due by the coming Saturday; none are waiting to review.
  const sat = new Date();
  sat.setDate(sat.getDate() + ((6 - sat.getDay() + 7) % 7));
  const satLabel = sat.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric" });
  const reviewReady = t.walkarounds_total - t.walkarounds_missing;
  const dateLine = new Date().toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric" });
  const fleetLine = `${data.fleet.trucks} truck${data.fleet.trucks === 1 ? "" : "s"}`
    + (data.fleet.trailers ? ` · ${data.fleet.trailers} trailer${data.fleet.trailers === 1 ? "" : "s"}` : "");
  const spend = data.spend_month;

  return (
    <div className="mx-auto max-w-6xl px-4 py-6 sm:px-6">
      {/* Header */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 className="display text-2xl font-bold">{data.carrier_name} today</h2>
          <p className="mt-1 text-sm text-steel">{dateLine} · {fleetLine}</p>
        </div>
        <div className="flex items-center gap-2">
          <Link href="/pti" className="btn-quiet !py-2 text-sm">Pre-trip board</Link>
          <Link href="/work-orders/new" className="btn !py-2 text-sm">+ New repair</Link>
        </div>
      </div>

      {/* KPI tiles */}
      <div className="mt-5 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Tile icon={I.droplet} tint="amber" label="Oil change overdue" value={t.oil_overdue} href="/fleet"
              sub={t.oil_overdue > 0 ? <span className="font-semibold text-danger">Service now</span> : <span className="text-faint">None overdue</span>} />
        <Tile icon={I.gauge} tint="amber" label="Oil due ≤ 1,000 mi" value={t.oil_due_soon} href="/fleet"
              sub={t.oil_due_soon > 0 ? <span className="font-semibold text-amber-ink">Coming up</span> : <span className="text-faint">None due soon</span>} />
        <Tile icon={I.clipboard} tint="teal" label="PTI issues unresolved" value={t.pti_unresolved} href="/pti"
              sub={t.pti_major > 0 ? <span className="font-semibold text-danger">{t.pti_major} major</span> : <span className="text-faint">{t.pti_unresolved > 0 ? "All minor" : "All clear"}</span>} />
        <Tile icon={I.camera} tint="teal" label="Walk-arounds missing" value={t.walkarounds_missing} href="/pti"
              sub={<span className="text-faint">due {satLabel} · {reviewReady === 0 ? "none" : reviewReady} to review</span>} />
        <Tile icon={I.box} tint="grape" label="Waiting on parts" value={t.requests_open} href="/repairs"
              sub={t.requests_open > 0 ? <span className="font-semibold text-amber-ink">In progress</span> : <span className="text-faint">None open</span>} />
        <Tile icon={I.doc} tint="sky" label="Documents holding dispatch" value={t.docs_holding} href="/fleet"
              sub={t.docs_holding > 0 ? <span><span className="font-semibold text-danger">{t.docs_expired} expired</span><span className="text-faint"> · {t.docs_missing} missing a paper</span></span> : <span className="text-faint">All papers on file</span>} />
        <Tile icon={I.wrench} tint="grape" label="In the shop now" value={t.in_shop_now} href="/work-orders"
              sub={t.in_shop_now > 0 ? <span className="font-semibold text-amber-ink">Being serviced</span> : <span className="text-faint">Nothing in the shop</span>} />
        <Tile icon={I.shield} tint="sky" label="Annual DOT due in 30 days" value={t.dot_due_30d} href="/fleet"
              sub={t.dot_expired > 0 ? <span className="font-semibold text-danger">{t.dot_expired} already expired</span> : <span className="text-faint">None expired</span>} />
      </div>

      {/* Main + rail */}
      <div className="mt-5 grid items-start gap-5 lg:grid-cols-[1fr_320px]">
        <NeedsDecision items={data.needs_decision} />

        <div className="flex flex-col gap-5">
          {/* In the shop */}
          <section className="card p-5">
            <div className="flex items-baseline justify-between">
              <h3 className="text-lg font-bold">In the shop</h3>
              <Link href="/work-orders" className="text-xs font-semibold text-pine hover:underline">Repairs →</Link>
            </div>
            {data.in_shop.length === 0 ? (
              <div className="mt-3 rounded-lg border border-dashed border-line bg-mist/50 px-4 py-8 text-center">
                <p className="text-sm font-semibold text-ink">Nothing in the shop</p>
                <p className="mt-1 text-xs text-steel">Open a repair when a unit goes in — it shows up here with its stage.</p>
                <Link href="/work-orders/new" className="btn-quiet mt-3 inline-block !py-1.5 text-xs">New repair</Link>
              </div>
            ) : (
              <ul className="mt-3 divide-y divide-line">
                {data.in_shop.map((s) => (
                  <li key={s.id}>
                    <Link href={s.href} className="-mx-2 flex items-center gap-2 rounded-lg px-2 py-2.5 transition-colors hover:bg-mist">
                      <UnitChip unit={s.unit} />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm font-medium">{s.shop_name || `WO-${s.wo_number}`}</span>
                        <span className="block text-xs text-faint">WO-{s.wo_number}</span>
                      </span>
                      <span className="shrink-0 rounded-full bg-amber-wash px-2 py-0.5 text-xs font-semibold text-amber-ink">{s.stage}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            )}
          </section>

          {/* This month's spend */}
          <section className="card p-5">
            <div className="flex items-baseline justify-between">
              <h3 className="text-lg font-bold">This month&apos;s spend</h3>
              <span className="text-xs font-semibold uppercase tracking-wide text-faint">{spend.label}</span>
            </div>
            <dl className="mt-3 space-y-2.5 text-sm">
              <div className="flex items-center justify-between gap-3">
                <dt className="text-steel">Maintenance</dt>
                <dd className="flex items-baseline gap-3 tabular-nums">
                  <span className="text-xs text-faint">{spend.prior_label} {fmtUsd(spend.prior_maintenance_cents)}</span>
                  <span className="font-semibold">{fmtUsd(spend.maintenance_cents)}</span>
                </dd>
              </div>
              <div className="flex items-center justify-between gap-3">
                <dt className="text-steel">Fuel</dt>
                <dd className="flex items-baseline gap-3 tabular-nums">
                  <span className="text-xs text-faint">{spend.prior_label} {fmtUsd(spend.prior_fuel_cents)}</span>
                  <span className="font-semibold">{fmtUsd(spend.fuel_cents)}</span>
                </dd>
              </div>
              <div className="flex items-center justify-between gap-3 border-t border-line pt-2.5">
                <dt className="font-semibold">Total</dt>
                <dd className="flex items-baseline gap-3 tabular-nums">
                  <span className="text-xs text-faint">{spend.prior_label} {fmtUsd(spend.prior_total_cents)}</span>
                  <span className="display font-bold">{fmtUsd(spend.total_cents)}</span>
                </dd>
              </div>
            </dl>
          </section>

          {/* Coming up */}
          <section className="card p-5">
            <div className="flex items-baseline justify-between">
              <h3 className="text-lg font-bold">Coming up</h3>
              <span className="text-xs font-semibold uppercase tracking-wide text-faint">Next 30 days</span>
            </div>
            {data.coming_up.length === 0 ? (
              <p className="mt-3 text-sm text-steel">No papers expiring soon.</p>
            ) : (
              <ul className="mt-3 space-y-2.5">
                {data.coming_up.map((c, i) => (
                  <li key={`${c.unit}-${c.title}-${i}`} className="flex items-center gap-2 text-sm">
                    <UnitChip unit={c.unit} />
                    <span className="min-w-0 flex-1 truncate">{c.title}</span>
                    <span className={`shrink-0 text-xs font-semibold ${c.days_left <= 7 ? "text-danger" : "text-amber-ink"}`}>
                      in {c.days_left} d
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}

export default function DashboardPage() {
  return (
    <AppShell title="Today">
      <DashboardInner />
    </AppShell>
  );
}

"use client";

import Link from "next/link";

/* Shared chrome for the Trucks / Trailers tables: KPI tiles, the Trucks↔Trailers
   toggle, and a small inline-icon set. Brand tokens only. */

type IconName =
  | "check" | "user" | "archive" | "wrench" | "alert" | "truck" | "person"
  | "search" | "box" | "link" | "map" | "shield" | "doc" | "trailer";

const PATHS: Record<IconName, React.ReactNode> = {
  check: <path d="M5 12.5 10 17 19 7" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />,
  user: <><circle cx="12" cy="8" r="3.4" stroke="currentColor" strokeWidth="1.8" /><path d="M5.5 19a6.5 6.5 0 0 1 13 0" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" /></>,
  archive: <><rect x="4" y="5" width="16" height="4" rx="1" stroke="currentColor" strokeWidth="1.8" /><path d="M6 9v9a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V9M10 13h4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" /></>,
  wrench: <path d="M15 7a4 4 0 0 1-5 4.9L6 16l2 2 4.1-4.1A4 4 0 0 0 17 9l-2 2-2-2 2-2Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />,
  alert: <><path d="M12 4 21 19H3L12 4Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><path d="M12 10v4M12 16.5v.5" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" /></>,
  truck: <><path d="M3 7h10v8H3zM13 10h4l3 3v2h-7z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><circle cx="7" cy="17" r="1.6" stroke="currentColor" strokeWidth="1.8" /><circle cx="17" cy="17" r="1.6" stroke="currentColor" strokeWidth="1.8" /></>,
  person: <><circle cx="12" cy="7.5" r="3" stroke="currentColor" strokeWidth="1.8" /><path d="M6 19a6 6 0 0 1 12 0" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" /></>,
  search: <><circle cx="11" cy="11" r="6" stroke="currentColor" strokeWidth="1.8" /><path d="m16 16 4 4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" /></>,
  box: <><path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><path d="M4 7.5 12 12l8-4.5M12 12v9" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /></>,
  link: <path d="M9.5 14.5 14.5 9.5M8 12l-2 2a3 3 0 0 0 4 4l2-2M16 12l2-2a3 3 0 0 0-4-4l-2 2" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />,
  map: <><path d="M12 21s6-5.3 6-10a6 6 0 1 0-12 0c0 4.7 6 10 6 10Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><circle cx="12" cy="11" r="2.2" stroke="currentColor" strokeWidth="1.8" /></>,
  shield: <path d="M12 3l7 2.5v5c0 4.5-3 7.5-7 9-4-1.5-7-4.5-7-9v-5L12 3Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />,
  doc: <><path d="M7 3h7l4 4v14a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1Z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><path d="M14 3v4h4" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /></>,
  trailer: <><path d="M3 8h13v7H3zM16 15h5M19 15a2 2 0 1 1-4 0" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" /><circle cx="8" cy="17" r="1.6" stroke="currentColor" strokeWidth="1.8" /></>,
};

export function TableIcon({ name, className = "h-5 w-5" }: { name: IconName; className?: string }) {
  return <svg viewBox="0 0 24 24" fill="none" className={className}>{PATHS[name]}</svg>;
}

export function StatTile({
  label, value, icon, tone,
}: {
  label: string;
  value: number;
  icon: IconName;
  tone?: "danger" | "amber";
}) {
  const badge = tone === "danger" ? "bg-danger-wash text-danger"
    : tone === "amber" ? "bg-amber-wash text-amber-ink"
    : "bg-pine-wash text-pine";
  return (
    <div className="card flex items-start justify-between gap-2 p-4">
      <div>
        <p className="text-[11px] font-semibold uppercase tracking-wide text-faint">{label}</p>
        <p className="display mt-1.5 text-2xl font-bold leading-none tabular-nums">{value}</p>
      </div>
      <span className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-lg ${badge}`}>
        <TableIcon name={icon} className="h-4 w-4" />
      </span>
    </div>
  );
}

export function FleetToggle({
  active, trucks, trailers,
}: {
  active: "trucks" | "trailers";
  trucks?: number;
  trailers?: number;
}) {
  const base = "flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-sm font-semibold transition-colors";
  const on = "bg-charcoal text-white";
  const off = "bg-mist text-steel hover:text-ink";
  return (
    <div className="flex gap-1 rounded-xl bg-mist/60 p-1">
      <Link href="/fleet" className={`${base} ${active === "trucks" ? on : off}`}>
        <TableIcon name="truck" className="h-4 w-4" />Trucks{trucks != null && <span className="tabular-nums opacity-70">{trucks}</span>}
      </Link>
      <Link href="/trailers" className={`${base} ${active === "trailers" ? on : off}`}>
        <TableIcon name="trailer" className="h-4 w-4" />Trailers{trailers != null && <span className="tabular-nums opacity-70">{trailers}</span>}
      </Link>
    </div>
  );
}

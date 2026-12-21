"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { Loader } from "@/components/Loader";
import { api } from "@/lib/api";

/* Contract for /api/fleet/pti/history. */
interface WeekCell { total: number; passed: number; failed: number; defects: number; pre: number; post: number }
interface CritCell { ok: number; defect: number; skipped: number }
interface Criterion extends CritCell { key: string; label: string; weeks: CritCell[] }
interface TruckHistory extends WeekCell {
  vehicle_id: string | null;
  unit_number: string | null;
  weeks: WeekCell[];
  criteria: Criterion[];
  drivers: string[];
  last_at: string | null;
}
interface History {
  month: string;
  month_label: string;
  weeks: { label: string; start: string; end: string }[];
  totals: { total: number; passed: number; failed: number; defects: number; trucks: number };
  trucks: TruckHistory[];
}

const pad = (n: number) => String(n).padStart(2, "0");

function shiftMonth(month: string, by: number): string {
  const [y, m] = month.split("-").map(Number);
  const d = new Date(y, m - 1 + by, 1);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}`;
}

function CritCellView({ c }: { c: CritCell }) {
  if (c.ok + c.defect + c.skipped === 0) return <span className="text-faint">–</span>;
  return (
    <span className="inline-flex flex-wrap justify-center gap-x-1.5 gap-y-0.5 text-xs font-semibold">
      {c.ok > 0 && <span className="text-pine">{c.ok} ok</span>}
      {c.defect > 0 && <span className="text-danger">{c.defect} defect</span>}
      {c.skipped > 0 && <span className="text-faint">{c.skipped} skipped</span>}
    </span>
  );
}

function TruckCard({ t, weeks }: { t: TruckHistory; weeks: History["weeks"] }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="card p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <span className="flex min-w-0 items-center gap-3">
          {t.vehicle_id ? (
            <Link href={`/fleet/${t.vehicle_id}`}
                  className="rounded bg-mist px-2 py-0.5 text-sm font-bold text-steel hover:text-ink">
              #{t.unit_number}
            </Link>
          ) : (
            <span className="rounded bg-mist px-2 py-0.5 text-sm font-bold text-steel">
              {t.unit_number ? `#${t.unit_number}` : "No truck"}
            </span>
          )}
          <span className="min-w-0 truncate text-sm text-steel">{t.drivers.join(", ") || "Driver"}</span>
        </span>
        <span className="flex shrink-0 flex-wrap items-center gap-2 text-xs font-semibold">
          <span className="rounded-full bg-mist px-2.5 py-1 text-steel">{t.total} inspections</span>
          <span className="rounded-full bg-pine/10 px-2.5 py-1 text-pine">{t.passed} passed</span>
          {t.failed > 0 && (
            <span className="rounded-full bg-danger/10 px-2.5 py-1 text-danger">
              {t.failed} failed · {t.defects} defect{t.defects === 1 ? "" : "s"}
            </span>
          )}
        </span>
      </div>

      {/* Week strip */}
      <div className="mt-3 grid gap-2" style={{ gridTemplateColumns: `repeat(${weeks.length}, minmax(0, 1fr))` }}>
        {weeks.map((w, i) => {
          const c = t.weeks[i];
          return (
            <div key={w.start}
                 className={`rounded-lg border p-2 text-center ${
                   c.total === 0 ? "border-dashed border-line bg-mist/40"
                     : c.failed > 0 ? "border-danger/30 bg-danger/5" : "border-pine/30 bg-pine/5"}`}>
              <p className="truncate text-[11px] font-medium text-steel">{w.label}</p>
              <p className={`text-lg font-bold tabular-nums ${c.total === 0 ? "text-faint" : "text-ink"}`}>
                {c.total}
              </p>
              <p className="truncate text-[11px] font-semibold">
                {c.total === 0 ? <span className="text-faint">none</span>
                  : c.failed > 0 ? <span className="text-danger">{c.failed} failed</span>
                  : <span className="text-pine">all passed</span>}
              </p>
            </div>
          );
        })}
      </div>

      <button onClick={() => setOpen((o) => !o)}
              className="mt-3 text-xs font-semibold text-pine hover:underline">
        {open ? "Hide checklist items" : `Show checklist items by week (${t.criteria.length})`}
      </button>
      {open && (
        <div className="mt-2 overflow-x-auto rounded-lg border border-line">
          <table className="w-full border-collapse text-sm">
            <thead className="bg-mist">
              <tr className="text-steel">
                <th className="px-3 py-2 text-left font-medium">Item</th>
                {weeks.map((w) => (
                  <th key={w.start} className="px-2 py-2 text-center font-medium whitespace-nowrap">{w.label}</th>
                ))}
                <th className="px-3 py-2 text-center font-medium">Month</th>
              </tr>
            </thead>
            <tbody>
              {t.criteria.map((c) => (
                <tr key={c.key} className="border-t border-line/60">
                  <td className={`px-3 py-1.5 ${c.defect > 0 ? "font-medium text-danger" : ""}`}>{c.label}</td>
                  {c.weeks.map((w, i) => (
                    <td key={i} className="px-2 py-1.5 text-center"><CritCellView c={w} /></td>
                  ))}
                  <td className="bg-mist/50 px-3 py-1.5 text-center"><CritCellView c={c} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/* One month of inspections per truck, week by week and item by item. */
export function PtiHistory() {
  const now = new Date();
  const thisMonth = `${now.getFullYear()}-${pad(now.getMonth() + 1)}`;
  const [month, setMonth] = useState(thisMonth);
  const [data, setData] = useState<History | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!month) return;
    let stale = false;
    api<History>("/api/fleet/pti/history", { params: { month } })
      .then((d) => { if (!stale) { setData(d); setError(null); } })
      .catch((e) => { if (!stale) setError(e instanceof Error ? e.message : "Failed to load"); });
    return () => { stale = true; };
  }, [month]);

  const loading = data === null || data.month !== month;

  return (
    <div className="mt-4">
      <div className="flex flex-wrap items-center gap-2">
        <button className="btn-quiet !px-3 !py-1.5 text-sm" aria-label="Previous month"
                onClick={() => setMonth(shiftMonth(month, -1))}>‹</button>
        <input type="month" className="field !w-auto !py-1.5 text-sm" aria-label="Month"
               value={month} max={thisMonth}
               onChange={(e) => { if (e.target.value) setMonth(e.target.value); }} />
        <button className="btn-quiet !px-3 !py-1.5 text-sm" aria-label="Next month"
                disabled={month >= thisMonth}
                onClick={() => setMonth(shiftMonth(month, 1))}>›</button>
        <Link href="/reports" className="ml-auto text-sm font-semibold text-pine hover:underline">
          Download as Excel / PDF →
        </Link>
      </div>

      {error ? (
        <div className="card mt-4 p-6"><p className="font-semibold text-danger">{error}</p></div>
      ) : loading ? (
        <div className="mt-6"><Loader /></div>
      ) : (
        <>
          <div className="mt-4 grid grid-cols-2 gap-2.5 sm:grid-cols-4">
            {([["Inspections", data.totals.total], ["Passed", data.totals.passed],
               ["Failed", data.totals.failed], ["Trucks inspected", data.totals.trucks]] as const)
              .map(([label, value]) => (
                <div key={label} className="rounded-lg bg-mist p-3">
                  <p className="text-xs text-steel">{label}</p>
                  <p className="text-lg font-bold tabular-nums">{value}</p>
                </div>
              ))}
          </div>
          {data.trucks.length === 0 ? (
            <p className="mt-4 rounded-lg border border-dashed border-line bg-mist/50 px-4 py-12 text-center text-sm text-steel">
              No inspections in {data.month_label}.
            </p>
          ) : (
            <div className="mt-4 space-y-2.5">
              {data.trucks.map((t) => (
                <TruckCard key={t.vehicle_id ?? `u:${t.unit_number}`} t={t} weeks={data.weeks} />
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}

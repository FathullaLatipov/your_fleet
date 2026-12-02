"use client";

import { Suspense, useEffect, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL ?? "";

interface Item { key: string; label: string; status: string; note?: string; photos?: string[] }
interface Report {
  unit_number: string | null; trailer_unit: string | null; driver_name: string | null;
  inspection_type: string; mode: string; result: string; defect_count: number;
  performed_at: string | null; lat: number | null; lng: number | null;
  location_label: string | null; video_path: string | null; items: Item[];
}

function BrandHeader() {
  return (
    <div className="mb-5 flex justify-center">
      <span className="flex items-center gap-2">
        <span className="flex h-6 w-6 items-center justify-center rounded-md" style={{ background: "var(--rd-primary)" }}>
          <svg viewBox="0 0 24 24" fill="none" className="h-3.5 w-3.5" style={{ color: "var(--rd-primary-fg)" }}>
            <path d="M3 7h10v8H3zM13 10h4l3 3v2h-7z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />
            <circle cx="7" cy="17" r="1.5" stroke="currentColor" strokeWidth="1.8" />
            <circle cx="17" cy="17" r="1.5" stroke="currentColor" strokeWidth="1.8" />
          </svg>
        </span>
        <span className="text-base font-semibold tracking-tight">YourFleet</span>
      </span>
    </div>
  );
}

const Shell = ({ children }: { children: React.ReactNode }) => (
  <div className="rd">
    <main className="mx-auto flex min-h-dvh w-full max-w-md flex-col px-4 pt-6 pb-12">
      <BrandHeader />
      <div className="flex flex-1 flex-col">{children}</div>
    </main>
  </div>
);

function ReportView() {
  const [state, setState] = useState<"loading" | "error" | "ok">("loading");
  const [rep, setRep] = useState<Report | null>(null);

  useEffect(() => {
    const p = new URLSearchParams(window.location.search);
    const id = p.get("id"); const k = p.get("k");
    if (!id || !k) { queueMicrotask(() => setState("error")); return; }
    fetch(`${API}/api/tg/report/${id}?k=${encodeURIComponent(k)}`)
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d: Report) => { setRep(d); setState("ok"); })
      .catch(() => setState("error"));
  }, []);

  if (state === "loading") return (
    <Shell><div className="rd-card flex items-center justify-center p-10">
      <span className="h-6 w-6 animate-spin rounded-full border-2 border-current border-t-transparent rd-muted" />
    </div></Shell>
  );
  if (state === "error" || !rep) return (
    <Shell><div className="rd-card p-8 text-center"><p className="text-4xl">🔒</p>
      <p className="mt-3 text-sm font-medium">This report link is invalid or expired.</p></div></Shell>
  );

  const pass = rep.result === "pass";
  const when = rep.performed_at ? new Date(rep.performed_at).toLocaleString() : "—";
  return (
    <Shell>
      <div className="rd-card p-5">
        <div className="flex items-center justify-between">
          <h1 className="text-xl font-semibold tracking-tight">
            {rep.inspection_type === "post" ? "Post-trip" : "Pre-trip"} inspection
          </h1>
          <span className="rounded-full px-2.5 py-1 text-xs font-semibold"
            style={pass
              ? { background: "var(--rd-success-wash)", color: "var(--rd-success)" }
              : { background: "var(--rd-destructive-wash)", color: "var(--rd-destructive)" }}>
            {pass ? "✓ Pass" : `⚠️ ${rep.defect_count} issue(s)`}
          </span>
        </div>

        <dl className="rd-divide mt-4 text-sm">
          {[
            ["Truck", rep.unit_number ? `#${rep.unit_number}` : "—"],
            ["Trailer", rep.trailer_unit ? `#${rep.trailer_unit}` : "—"],
            ["Driver", rep.driver_name || "—"],
            ["When", when],
            ["Location", rep.location_label || (rep.lat != null ? `${rep.lat}, ${rep.lng}` : "Not shared")],
          ].map(([k, v]) => (
            <div key={k} className="flex items-center justify-between py-2.5">
              <dt className="rd-muted">{k}</dt><dd className="font-medium">{v}</dd>
            </div>
          ))}
        </dl>
      </div>

      {rep.mode === "video" && (
        <div className="rd-card mt-3 p-4">
          <p className="text-sm font-medium">Walk-around video</p>
          {rep.video_path ? (
            <video src={`${API}${rep.video_path}`} controls playsInline preload="metadata"
              className="mt-2 w-full rounded-lg border" style={{ borderColor: "var(--rd-border)" }} />
          ) : (
            <p className="mt-1 text-xs rd-muted">No video attached yet.</p>
          )}
        </div>
      )}

      <ul className="rd-card rd-divide mt-3 overflow-hidden p-0">
        {rep.items.map((it, i) => (
          <li key={i} className="px-4 py-3 text-sm">
            <div className="flex items-center justify-between gap-3">
              <span className="min-w-0 truncate">{it.label}</span>
              <span className="shrink-0 text-xs font-medium">
                {it.status === "defect" ? <span style={{ color: "var(--rd-destructive)" }}>⚠️ Issue</span>
                  : it.status === "skipped" ? <span className="rd-muted">Skipped</span>
                  : <span style={{ color: "var(--rd-success)" }}>✓ OK</span>}
              </span>
            </div>
            {it.note ? <p className="mt-1 text-xs rd-muted">{it.note}</p> : null}
            {it.photos && it.photos.length > 0 && (
              <div className="mt-2 flex flex-wrap gap-2">
                {it.photos.map((u, j) => (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img key={j} src={`${API}${u}`} alt="" className="h-20 w-20 rounded-lg object-cover" />
                ))}
              </div>
            )}
          </li>
        ))}
      </ul>
    </Shell>
  );
}

export default function ReportPage() {
  return (
    <Suspense fallback={<Shell><div className="rd-card p-10" /></Shell>}>
      <ReportView />
    </Suspense>
  );
}

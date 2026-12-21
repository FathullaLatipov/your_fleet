"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { Loader } from "@/components/Loader";
import { PtiHistory } from "@/components/PtiHistory";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";

const MEDIA = process.env.NEXT_PUBLIC_API_URL ?? "";

/* Gemini's read of an item's photo. Kept even when clean, so a reviewed photo
   is distinguishable from one the AI never looked at. */
interface AiSuggestion {
  defect: boolean; severity: string | null; description: string;
  seen?: string; matches?: boolean;
}
interface PtiItem { key: string; label: string; status: string; note: string; photos?: string[]; ai?: AiSuggestion }
interface Pti {
  id: string;
  vehicle_id: string | null;
  unit_number: string | null;
  driver_name: string | null;
  inspection_type: string;
  mode: string;
  result: "pass" | "fail";
  defect_count: number;
  items: PtiItem[];
  video_path: string | null;
  trailer_unit: string | null;
  performed_at: string;
}

function fmt(iso: string) {
  return new Date(iso).toLocaleString("en-US",
    { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
}

function PtiCard({ p, reload, autoOpen }: { p: Pti; reload: () => void; autoOpen: boolean }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");
  const ref = useRef<HTMLDivElement>(null);
  const aiCount = p.items.filter((i) => i.ai?.defect).length;

  // Opened from a truck's PTI-defect link (/pti?id=…): expand and scroll to it.
  useEffect(() => {
    if (!autoOpen) return;
    queueMicrotask(() => setOpen(true));
    ref.current?.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [autoOpen]);

  const act = async (key: string, action: "confirm" | "dismiss") => {
    setBusy(`${action}:${key}`);
    try { await api(`/api/fleet/pti/${p.id}/items/${key}/${action}`, { method: "POST" }); reload(); }
    catch { /* ignore */ } finally { setBusy(""); }
  };

  return (
    <div ref={ref} className={`card p-4 ${autoOpen ? "ring-2 ring-pine/50" : ""}`}>
      <button onClick={() => setOpen((o) => !o)} className="flex w-full items-center justify-between gap-3 text-left">
        <span className="flex min-w-0 items-center gap-3">
          {p.vehicle_id ? (
            <Link href={`/fleet/${p.vehicle_id}`} onClick={(e) => e.stopPropagation()}
                  className="rounded bg-mist px-2 py-0.5 text-sm font-bold text-steel hover:text-ink">
              #{p.unit_number}
            </Link>
          ) : <span className="rounded bg-mist px-2 py-0.5 text-sm font-bold text-steel">#{p.unit_number ?? "—"}</span>}
          <span className="min-w-0">
            <span className="block truncate text-sm font-medium">{p.driver_name ?? "Driver"}</span>
            <span className="block text-xs text-faint">
              {p.inspection_type === "post" ? "Post-trip" : "Pre-trip"} · {fmt(p.performed_at)}
            </span>
          </span>
        </span>
        <span className="flex shrink-0 items-center gap-2">
          {aiCount > 0 && (
            <span className="rounded-full bg-amber-wash px-2 py-0.5 text-xs font-semibold text-amber-ink">
              ⚡ AI: {aiCount}
            </span>
          )}
          {p.result === "pass" ? (
            <span className="rounded-full bg-pine-wash px-2.5 py-0.5 text-xs font-semibold text-pine">Passed</span>
          ) : (
            <span className="rounded-full bg-danger-wash px-2.5 py-0.5 text-xs font-semibold text-danger">
              {p.defect_count} defect{p.defect_count === 1 ? "" : "s"}
            </span>
          )}
        </span>
      </button>
      {open && (
        <div className="mt-3 border-t border-line pt-3">
          {p.mode === "video" && (
            <div className="mb-3">
              <p className="text-xs font-semibold text-steel">Walk-around video</p>
              {p.video_path ? (
                <video src={`${MEDIA}${p.video_path}`} controls playsInline preload="metadata"
                       className="mt-1.5 w-full max-w-sm rounded-lg border border-line" />
              ) : (
                <p className="mt-1 text-xs text-faint">No video attached.</p>
              )}
            </div>
          )}
        <ul className="space-y-2.5 text-sm">
          {p.items.map((i) => (
            <li key={i.key}>
              <div className="flex items-start justify-between gap-3">
                <span className="min-w-0">
                  <span className={i.status === "defect" ? "font-medium text-danger" : "text-ink"}>{i.label}</span>
                  {i.note && <span className="block text-xs text-steel">{i.note}</span>}
                </span>
                <span className="shrink-0 text-xs font-semibold">
                  {i.status === "defect" ? <span className="text-danger">⚠️ Defect</span>
                    : i.status === "skipped" ? <span className="text-faint">Skipped</span>
                    : <span className="text-pine">✓ OK</span>}
                </span>
              </div>
              {i.photos && i.photos.length > 0 && (
                <div className="mt-1.5 flex flex-wrap gap-1.5">
                  {i.photos.map((ph, n) => (
                    <a key={n} href={`${MEDIA}${ph}`} target="_blank" rel="noopener noreferrer">
                      {/* eslint-disable-next-line @next/next/no-img-element */}
                      <img src={`${MEDIA}${ph}`} alt="" className="h-16 w-16 rounded-md object-cover" />
                    </a>
                  ))}
                </div>
              )}
              {i.ai && !i.ai.defect && (
                <p className="mt-1.5 text-xs text-steel">
                  {i.ai.matches === false ? (
                    <span className="font-semibold text-amber-ink">
                      AI: photo may not show {i.label.toLowerCase()}
                    </span>
                  ) : (
                    <span className="font-semibold text-pine">AI checked: no visible issues</span>
                  )}
                  {i.ai.seen && <span> · sees {i.ai.seen}</span>}
                </p>
              )}
              {i.ai?.defect && (
                <div className="mt-1.5 rounded-lg border border-amber/40 bg-amber-wash/50 p-2.5">
                  <p className="text-xs font-semibold text-amber-ink">
                    ⚡ AI suggests a possible defect{i.ai.severity ? ` (${i.ai.severity})` : ""}
                  </p>
                  {i.ai.description && <p className="mt-0.5 text-xs text-steel">{i.ai.description}</p>}
                  <div className="mt-2 flex gap-2">
                    <button onClick={() => act(i.key, "confirm")} disabled={busy !== ""}
                            className="btn-danger !py-1 !px-2.5 text-xs">
                      {busy === `confirm:${i.key}` ? "…" : "Confirm defect"}
                    </button>
                    <button onClick={() => act(i.key, "dismiss")} disabled={busy !== ""}
                            className="btn-quiet !py-1 !px-2.5 text-xs">
                      {busy === `dismiss:${i.key}` ? "…" : "Dismiss"}
                    </button>
                  </div>
                </div>
              )}
            </li>
          ))}
        </ul>
        </div>
      )}
    </div>
  );
}

function PtiInner() {
  const { user } = useAuth();
  const [list, setList] = useState<Pti[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<"all" | "pre" | "post">("all");
  const [view, setView] = useState<"latest" | "history">("latest");
  const [targetId, setTargetId] = useState<string | null>(null);

  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get("id");
    if (id) queueMicrotask(() => setTargetId(id));
  }, []);

  const load = useCallback(() => {
    api<Pti[]>("/api/fleet/pti").then((d) => { setList(d); setError(null); })
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load"));
  }, []);
  useEffect(() => { if (user) load(); }, [user, load]);

  const shown = (list ?? []).filter((p) => filter === "all" || p.inspection_type === filter);

  return (
    <div className="mx-auto max-w-3xl px-4 py-6 sm:px-6">
      <div>
        <h2 className="display text-2xl font-bold">Inspections</h2>
        <p className="mt-1 text-sm text-steel">
          Pre-trip and post-trip inspections submitted by drivers via Telegram. Set it up in{" "}
          <Link href="/profile" className="font-semibold text-pine hover:underline">Profile → Inspections</Link>.
        </p>
      </div>

      {/* Latest submissions, or the month-by-week history per truck */}
      <div className="mt-4 inline-flex rounded-lg border border-line bg-mist p-0.5">
        {([["latest", "Latest"], ["history", "History by truck"]] as const).map(([k, label]) => (
          <button key={k} onClick={() => setView(k)}
                  className={`rounded-md px-3.5 py-1.5 text-sm font-semibold transition-colors ${
                    view === k ? "bg-panel text-ink shadow-sm" : "text-steel hover:text-ink"}`}>
            {label}
          </button>
        ))}
      </div>

      {view === "history" ? <PtiHistory /> : (<>
      {/* Type filter */}
      <div className="mt-4 flex gap-1">
        {([["all", "All"], ["pre", "Pre-trip"], ["post", "Post-trip"]] as const).map(([k, label]) => (
          <button key={k} onClick={() => setFilter(k)}
                  className={`rounded-full px-3.5 py-1.5 text-sm font-semibold transition-colors ${
                    filter === k ? "bg-charcoal text-white" : "bg-mist text-steel hover:text-ink"}`}>
            {label}
          </button>
        ))}
      </div>

      {error ? (
        <div className="card mt-5 p-6">
          <p className="font-semibold text-danger">{error}</p>
          <button className="btn-quiet mt-3 !py-2 text-sm" onClick={load}>Try again</button>
        </div>
      ) : list === null ? (
        <div className="mt-6"><Loader /></div>
      ) : shown.length === 0 ? (
        <p className="mt-6 rounded-lg border border-dashed border-line bg-mist/50 px-4 py-12 text-center text-sm text-steel">
          {list.length === 0 ? (
            <>No inspections yet. Invite a driver from{" "}
              <Link href="/profile" className="font-semibold text-pine hover:underline">Profile → Inspections</Link>.</>
          ) : `No ${filter === "pre" ? "pre-trip" : "post-trip"} inspections yet.`}
        </p>
      ) : (
        <div className="mt-5 space-y-2.5">
          {shown.map((p) => <PtiCard key={p.id} p={p} reload={load} autoOpen={p.id === targetId} />)}
        </div>
      )}
      </>)}
    </div>
  );
}

export default function PtiPage() {
  return (
    <AppShell title="Inspections">
      <PtiInner />
    </AppShell>
  );
}

"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL ?? "";

interface Truck { id: string; unit_number: string }
interface Check { key: string; label: string }
interface Ctx { driver_name: string; trucks: Truck[]; checklist: Check[] }

type ItemState = { photos: File[]; urls: string[]; issue: boolean; note: string; skipped: boolean; done: boolean };

/* eslint-disable @typescript-eslint/no-explicit-any */
function tgApp(): any {
  if (typeof window === "undefined") return null;
  return (window as any).Telegram?.WebApp ?? null;
}

/* Centered brand lockup (logo mark + wordmark), shadcn/warm-neutral style. */
function BrandHeader() {
  return (
    <div className="mb-5 flex justify-center">
      <span className="flex items-center gap-2">
        <span className="flex h-6 w-6 items-center justify-center rounded-md"
              style={{ background: "var(--rd-primary)" }}>
          <svg viewBox="0 0 24 24" fill="none" className="h-3.5 w-3.5"
               style={{ color: "var(--rd-primary-fg)" }}>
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

export default function PtiMiniApp() {
  const [stage, setStage] = useState<"loading" | "error" | "setup" | "checklist" | "summary" | "done">("loading");
  const [error, setError] = useState<string>("");
  const [ctx, setCtx] = useState<Ctx | null>(null);
  const initDataRef = useRef<string>("");

  const [truckId, setTruckId] = useState<string>("");
  const [inspType, setInspType] = useState<"pre" | "post">("pre");
  const [items, setItems] = useState<Record<string, ItemState>>({});
  const [idx, setIdx] = useState(0);
  const [overall, setOverall] = useState<"" | "all_good" | "found_issue">("");
  const [sending, setSending] = useState(false);
  const [doneResult, setDoneResult] = useState<{ result: string; defects: number } | null>(null);

  // Boot: wait for the Telegram SDK, then load context.
  useEffect(() => {
    // Browser preview (no Telegram): /tg/pti?demo=1 loads a mock checklist so
    // the whole flow can be reviewed outside Telegram. Harmless — no network.
    if (typeof window !== "undefined" && new URLSearchParams(window.location.search).get("demo") === "1") {
      const mock: Ctx = {
        driver_name: "Rasulov",
        trucks: [{ id: "t1", unit_number: "0205" }, { id: "t2", unit_number: "0989" }],
        checklist: [
          { key: "lights", label: "Lights & reflectors" },
          { key: "tires", label: "Tires & wheels" },
          { key: "brakes", label: "Brakes & air lines" },
          { key: "coupling", label: "Coupling & fifth wheel" },
          { key: "fluids", label: "Fluids & leaks" },
          { key: "cab", label: "Cab & safety gear" },
        ],
      };
      setCtx(mock);
      setItems(Object.fromEntries(mock.checklist.map((c) => [c.key,
        { photos: [], urls: [], issue: false, note: "", skipped: false, done: false }])));
      setTruckId("t1");
      setStage("setup");
      return;
    }
    let tries = 0;
    const boot = async () => {
      const tg = tgApp();
      if (!tg) {
        if (tries++ < 40) { setTimeout(boot, 100); return; }
        setError("Open this from the YourFleet bot in Telegram."); setStage("error"); return;
      }
      try { tg.ready(); tg.expand(); } catch { /* ignore */ }
      initDataRef.current = tg.initData || "";
      if (!initDataRef.current) {
        setError("Open this from the YourFleet bot in Telegram."); setStage("error"); return;
      }
      try {
        const fd = new FormData();
        fd.append("init_data", initDataRef.current);
        const res = await fetch(`${API}/api/tg/context`, { method: "POST", body: fd });
        if (res.status === 403) { setError("You're not connected yet. Ask dispatch for a connect code."); setStage("error"); return; }
        if (!res.ok) { setError("Couldn't load your fleet. Try again from the bot."); setStage("error"); return; }
        const data: Ctx = await res.json();
        setCtx(data);
        setItems(Object.fromEntries(data.checklist.map((c) => [c.key,
          { photos: [], urls: [], issue: false, note: "", skipped: false, done: false }])));
        setTruckId(data.trucks[0]?.id ?? "");
        setStage("setup");
      } catch { setError("Network error. Try again from the bot."); setStage("error"); }
    };
    boot();
  }, []);

  const checklist = ctx?.checklist ?? [];
  const cur = checklist[idx];
  const curState = cur ? items[cur.key] : undefined;

  const setItem = useCallback((key: string, patch: Partial<ItemState>) => {
    setItems((m) => ({ ...m, [key]: { ...m[key], ...patch } }));
  }, []);

  const addPhotos = (key: string, files: FileList | null) => {
    if (!files || files.length === 0) return;
    const arr = Array.from(files);
    setItems((m) => ({
      ...m, [key]: {
        ...m[key],
        photos: [...m[key].photos, ...arr],
        urls: [...m[key].urls, ...arr.map((f) => URL.createObjectURL(f))],
      },
    }));
  };

  const advance = (key: string, how: "next" | "skip") => {
    setItem(key, how === "skip" ? { skipped: true, done: true } : { skipped: false, done: true });
    if (idx + 1 < checklist.length) setIdx(idx + 1);
    else setStage("summary");
  };

  const summary = useMemo(() => {
    const flagged = checklist.filter((c) => items[c.key]?.issue);
    const photos = checklist.reduce((n, c) => n + (items[c.key]?.photos.length ?? 0), 0);
    return { flagged, photos };
  }, [checklist, items]);

  const send = async () => {
    if (!overall || sending) return;
    setSending(true); setError("");
    // Browser preview: don't hit the network, just show the done screen.
    if (typeof window !== "undefined" && new URLSearchParams(window.location.search).get("demo") === "1") {
      setDoneResult({ result: overall === "all_good" ? "pass" : "fail", defects: summary.flagged.length });
      setStage("done");
      return;
    }
    try {
      const payloadItems = checklist.map((c) => {
        const s = items[c.key];
        const status = s.issue ? "defect" : s.skipped ? "skipped" : "ok";
        return { key: c.key, label: c.label, status, note: s.issue ? s.note : "" };
      });
      const fd = new FormData();
      fd.append("init_data", initDataRef.current);
      fd.append("payload", JSON.stringify({ vehicle_id: truckId || null, inspection_type: inspType, overall, items: payloadItems }));
      checklist.forEach((c) => {
        items[c.key].photos.forEach((f, i) => fd.append("photos", f, `${c.key}__${i}.jpg`));
      });
      const res = await fetch(`${API}/api/tg/submit`, { method: "POST", body: fd });
      if (!res.ok) { setError("Couldn't submit. Please try again."); setSending(false); return; }
      const r = await res.json();
      setDoneResult({ result: r.result, defects: r.defects });
      setStage("done");
      setTimeout(() => { try { tgApp()?.close(); } catch { /* ignore */ } }, 2500);
    } catch { setError("Network error. Please try again."); setSending(false); }
  };

  // ---- render ----
  const Shell = ({ children }: { children: React.ReactNode }) => (
    <div className="rd">
      <main className="mx-auto flex min-h-dvh w-full max-w-md flex-col px-4 pt-6 pb-12">
        <BrandHeader />
        <div className="flex flex-1 flex-col">{children}</div>
      </main>
    </div>
  );

  const unitLabel = ctx?.trucks.find((t) => t.id === truckId)?.unit_number;

  if (stage === "loading") return (
    <Shell>
      <div className="rd-card flex flex-col items-center gap-4 p-10 text-center">
        <span className="h-6 w-6 animate-spin rounded-full border-2 border-current border-t-transparent rd-muted" />
        <p className="text-sm rd-muted">Loading…</p>
      </div>
    </Shell>
  );

  if (stage === "error") return (
    <Shell>
      <div className="rd-card p-8 text-center">
        <p className="text-4xl">🔌</p>
        <p className="mt-3 text-sm font-medium">{error}</p>
      </div>
    </Shell>
  );

  if (stage === "setup" && ctx) return (
    <Shell>
      <div className="rd-card p-5">
        <h1 className="text-xl font-semibold tracking-tight">Hi {ctx.driver_name} 👋</h1>
        <p className="mt-1 text-sm rd-muted">Let&apos;s run your inspection.</p>

        <p className="mt-5 text-sm font-medium">Which truck?</p>
        {ctx.trucks.length === 0 ? (
          <p className="mt-2 text-sm rd-muted">No trucks on your fleet yet — ask dispatch.</p>
        ) : (
          <select className="rd-field mt-2" value={truckId} onChange={(e) => setTruckId(e.target.value)}>
            {ctx.trucks.map((t) => <option key={t.id} value={t.id}>#{t.unit_number}</option>)}
          </select>
        )}

        <p className="mt-5 text-sm font-medium">Which inspection is this?</p>
        <div className="mt-2 grid grid-cols-2 gap-3">
          {([["pre", "Pre-trip", "Before you roll out"], ["post", "Post-trip", "After your run"]] as const).map(([k, t, s]) => {
            const sel = inspType === k;
            return (
              <button key={k} onClick={() => setInspType(k)}
                className="rounded-lg border p-4 text-left transition-colors"
                style={{
                  borderColor: sel ? "var(--rd-primary)" : "var(--rd-border)",
                  background: sel ? "var(--rd-muted)" : "var(--rd-card)",
                }}>
                <span className="block text-sm font-semibold">{t}</span>
                <span className="mt-0.5 block text-xs rd-muted">{s}</span>
              </button>
            );
          })}
        </div>

        <button className="rd-btn mt-6 w-full" disabled={!truckId}
          onClick={() => { setIdx(0); setStage("checklist"); }}>
          Start inspection
        </button>
      </div>
    </Shell>
  );

  if (stage === "checklist" && cur && curState) return (
    <Shell>
      <div className="flex items-center justify-between text-xs rd-muted">
        <span>Step {idx + 1} of {checklist.length}</span>
        <span>#{unitLabel}</span>
      </div>
      <div className="mt-1.5 h-1.5 overflow-hidden rounded-full" style={{ background: "var(--rd-muted)" }}>
        <div className="h-full rounded-full transition-all" style={{ width: `${(idx / checklist.length) * 100}%`, background: "var(--rd-primary)" }} />
      </div>

      <div className="rd-card mt-4 p-5">
        <h2 className="text-lg font-semibold tracking-tight">{cur.label}</h2>
        <p className="mt-1 text-sm rd-muted">Take a clear photo, or skip if not applicable.</p>

        {curState.urls.length > 0 && (
          <div className="mt-3 flex flex-wrap gap-2">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            {curState.urls.map((u, i) => <img key={i} src={u} alt="" className="h-20 w-20 rounded-lg object-cover" />)}
          </div>
        )}

        <label className="rd-btn-outline mt-3 w-full cursor-pointer">
          📷 {curState.photos.length ? "Add another photo" : "Take photo"}
          <input type="file" accept="image/*" capture="environment" multiple className="hidden"
            onChange={(e) => addPhotos(cur.key, e.target.files)} />
        </label>

        <button onClick={() => setItem(cur.key, { issue: !curState.issue })}
          className="mt-3 flex h-11 w-full items-center justify-center rounded-lg border text-sm font-medium transition-colors"
          style={curState.issue
            ? { borderColor: "var(--rd-destructive)", background: "var(--rd-destructive-wash)", color: "var(--rd-destructive)" }
            : { borderColor: "var(--rd-border)", background: "var(--rd-card)", color: "var(--rd-muted-fg)" }}>
          {curState.issue ? "⚠️ Problem flagged" : "⚠️ Report a problem"}
        </button>
        {curState.issue && (
          <textarea className="rd-field mt-2" rows={2} placeholder="What's wrong? (optional)"
            value={curState.note} onChange={(e) => setItem(cur.key, { note: e.target.value })} />
        )}

        <div className="mt-5 flex gap-2">
          <button className="rd-btn-outline flex-1" onClick={() => advance(cur.key, "skip")}>Skip</button>
          <button className="rd-btn flex-1" onClick={() => advance(cur.key, "next")}>
            {idx + 1 < checklist.length ? "Next" : "Review"}
          </button>
        </div>
      </div>
    </Shell>
  );

  if (stage === "summary") return (
    <Shell>
      <h1 className="text-xl font-semibold tracking-tight">Review &amp; send</h1>
      <p className="mt-1 text-sm rd-muted">
        #{unitLabel} · {inspType === "pre" ? "Pre-trip" : "Post-trip"} · {summary.photos} photo{summary.photos === 1 ? "" : "s"}
      </p>

      <ul className="rd-card rd-divide mt-4 overflow-hidden p-0">
        {checklist.map((c) => {
          const s = items[c.key];
          return (
            <li key={c.key} className="flex items-center justify-between gap-3 px-4 py-3 text-sm">
              <span className="min-w-0 truncate">{c.label}</span>
              <span className="shrink-0 text-xs font-medium">
                {s.issue ? <span style={{ color: "var(--rd-destructive)" }}>⚠️ Issue</span>
                  : s.skipped ? <span className="rd-muted">Skipped</span>
                  : <span style={{ color: "var(--rd-success)" }}>✓ OK{s.photos.length ? ` · ${s.photos.length}📷` : ""}</span>}
              </span>
            </li>
          );
        })}
      </ul>

      <p className="mt-5 text-sm font-medium">Anything wrong? <span className="font-normal rd-muted">Your office sees this first.</span></p>
      <div className="mt-2 grid grid-cols-2 gap-3">
        <button onClick={() => setOverall("all_good")}
          className="flex h-16 items-center justify-center rounded-lg border text-sm font-semibold transition-colors"
          style={overall === "all_good"
            ? { borderColor: "var(--rd-success)", background: "var(--rd-success-wash)", color: "var(--rd-success)" }
            : { borderColor: "var(--rd-border)", background: "var(--rd-card)" }}>👍 All good</button>
        <button onClick={() => setOverall("found_issue")}
          className="flex h-16 items-center justify-center rounded-lg border text-sm font-semibold transition-colors"
          style={overall === "found_issue"
            ? { borderColor: "var(--rd-destructive)", background: "var(--rd-destructive-wash)", color: "var(--rd-destructive)" }
            : { borderColor: "var(--rd-border)", background: "var(--rd-card)" }}>⚠️ Found an issue</button>
      </div>

      {error && <p className="mt-3 text-sm font-medium" style={{ color: "var(--rd-destructive)" }}>{error}</p>}
      <button className="rd-btn mt-5 w-full" disabled={!overall || sending} onClick={send}>
        {sending ? "Sending…" : "Send"}
      </button>
      {!overall && <p className="mt-2 text-center text-xs rd-muted">Answer the question above first.</p>}
      <button className="mt-3 w-full text-sm rd-muted" onClick={() => { setIdx(0); setStage("checklist"); }}>← Back to checklist</button>
    </Shell>
  );

  if (stage === "done") return (
    <Shell>
      <div className="rd-card p-8 text-center">
        <p className="text-5xl">{doneResult?.result === "pass" ? "✅" : "⚠️"}</p>
        <p className="mt-3 text-lg font-semibold tracking-tight">Inspection sent</p>
        <p className="mt-1 text-sm rd-muted">
          {doneResult?.result === "pass" ? "All good — safe travels!"
            : `${doneResult?.defects} issue(s) reported. Dispatch has been notified.`}
        </p>
      </div>
    </Shell>
  );

  return null;
}

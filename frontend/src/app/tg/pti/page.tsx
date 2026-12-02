"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL ?? "";

interface Truck { id: string; unit_number: string }
interface Trailer { id: string; unit_number: string }
interface Check { key: string; label: string; desc: string; example: string }
interface Ctx { driver_name: string; trucks: Truck[]; trailers: Trailer[]; checklist: Check[] }

type ItemState = { photos: File[]; urls: string[]; issue: boolean; note: string; skipped: boolean; done: boolean };
type Loc = { lat: number; lng: number } | null;

/* eslint-disable @typescript-eslint/no-explicit-any */
function tgApp(): any {
  if (typeof window === "undefined") return null;
  return (window as any).Telegram?.WebApp ?? null;
}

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

const Shell = ({ children }: { children: React.ReactNode }) => (
  <div className="rd">
    <main className="mx-auto flex min-h-dvh w-full max-w-md flex-col px-4 pt-6 pb-12">
      <BrandHeader />
      <div className="flex flex-1 flex-col">{children}</div>
    </main>
  </div>
);

/* The driver uploads one clip in the mini-app; this is the hard cap. */
const MAX_VIDEO_MB = 50;

/* One continuous walk-around video covers all of these, in order. */
const VIDEO_STEPS: [string, string][] = [
  ["In-cab gauges", "The dash gauges with the air pressure readable — engine running, headlights and four-way flashers on for the walk."],
  ["Front of truck", "The front of the tractor, bumper to windshield, with both headlights lit."],
  ["Driver side of tractor", "The left front corner of the tractor — steer tire, cab door, and steps."],
  ["Left steer tire", "The left steer tire up close — tread, sidewall, and lug nuts."],
  ["Left drive tires", "The left drive tires up close — both duals and the gap between them."],
  ["Left trailer tires", "Still on the driver side — the left trailer tires up close, both duals and the gap between them."],
  ["Trailer, driver side and rear", "The left side of the trailer and its rear doors from the back corner — tires, mudflap, and reflective tape."],
  ["Rear of trailer", "The rear doors, tail lights, reflective tape, and license plate."],
  ["Right trailer tires", "Around on the passenger side — the right trailer tires up close, both duals and the gap between them."],
  ["Right drive tires", "Further up the right side — the right drive tires up close, both duals and the gap between them."],
  ["Right steer tire", "The right steer tire up close — tread, sidewall, and lug nuts — ending at the cab door."],
];

export default function PtiMiniApp() {
  const [stage, setStage] = useState<"loading" | "error" | "setup" | "location" | "checklist" | "video" | "summary" | "done">("loading");
  const [error, setError] = useState<string>("");
  const [ctx, setCtx] = useState<Ctx | null>(null);
  const initDataRef = useRef<string>("");
  const tokenRef = useRef<string>("");

  const [mode, setMode] = useState<"photo" | "video">("photo");
  const [name, setName] = useState<string>("");
  const [truckUnit, setTruckUnit] = useState<string>("");
  const [trailerUnit, setTrailerUnit] = useState<string>("");
  const [inspType, setInspType] = useState<"pre" | "post">("pre");
  const [loc, setLoc] = useState<Loc>(null);
  const [locating, setLocating] = useState(false);
  const [video, setVideo] = useState<File | null>(null);
  const [videoUrl, setVideoUrl] = useState<string>("");
  const [items, setItems] = useState<Record<string, ItemState>>({});
  const [idx, setIdx] = useState(0);
  const [overall, setOverall] = useState<"" | "all_good" | "found_issue">("");
  const [sending, setSending] = useState(false);
  const [progress, setProgress] = useState(0);  // upload %, -1 = processing on server
  const [doneResult, setDoneResult] = useState<{ result: string; defects: number } | null>(null);

  const isDemo = () => typeof window !== "undefined" && new URLSearchParams(window.location.search).get("demo") === "1";

  // Attach whichever credential we have (link token or Telegram initData).
  const authFields = (fd: FormData) => {
    if (tokenRef.current) fd.append("t", tokenRef.current);
    else fd.append("init_data", initDataRef.current);
  };

  const loadCtx = useCallback((data: Ctx) => {
    setCtx(data);
    setName(data.driver_name || "");
    setItems(Object.fromEntries(data.checklist.map((c) => [c.key,
      { photos: [], urls: [], issue: false, note: "", skipped: false, done: false }])));
    setStage("setup");
  }, []);

  useEffect(() => {
    if (isDemo()) {
      queueMicrotask(() => loadCtx({
        driver_name: "Rasulov",
        trucks: [{ id: "t1", unit_number: "104" }, { id: "t2", unit_number: "0989" }],
        trailers: [{ id: "r1", unit_number: "50" }, { id: "r2", unit_number: "77" }],
        checklist: [
          { key: "gauges", label: "In-cab gauges", desc: "Dash with the engine running — air pressure, oil, warning lights all clear.", example: "/pti/gauges.webp" },
          { key: "front", label: "Front of truck", desc: "Bumper to windshield, with headlights and signals on.", example: "/pti/front.webp" },
          { key: "driver_tractor", label: "Driver side of tractor", desc: "The whole left side of the cab — doors, steps, fuel tank, mirrors.", example: "/pti/driver_tractor.webp" },
          { key: "left_steer", label: "Left steer tire", desc: "Front-left tire and wheel — tread, sidewall, and lug nuts.", example: "/pti/left_steer.webp" },
          { key: "left_drive", label: "Left drive tires", desc: "Both rear tractor tires on the left — no flats, no cuts.", example: "/pti/left_drive.webp" },
          { key: "left_trailer", label: "Left trailer tires", desc: "The trailer tires on the left side — tread and inflation.", example: "/pti/left_trailer.webp" },
          { key: "rear_trailer", label: "Rear of trailer", desc: "Doors, lights, bumper and license plate at the back.", example: "/pti/rear_trailer.webp" },
          { key: "right_trailer", label: "Right trailer tires", desc: "The trailer tires on the right side — tread and inflation.", example: "/pti/right_trailer.webp" },
          { key: "right_drive", label: "Right drive tires", desc: "Both rear tractor tires on the right — no flats, no cuts.", example: "/pti/right_drive.webp" },
          { key: "right_steer", label: "Right steer tire", desc: "Front-right tire and wheel — tread, sidewall, and lug nuts.", example: "/pti/right_steer.webp" },
        ],
      }));
      return;
    }
    // Tokenized link (works in group chats): /tg/pti?t=<token>.
    const tok = typeof window !== "undefined" ? new URLSearchParams(window.location.search).get("t") : null;
    const fetchCtx = async () => {
      try {
        const fd = new FormData();
        authFields(fd);
        const res = await fetch(`${API}/api/tg/context`, { method: "POST", body: fd });
        if (res.status === 401) { setError("This inspection link is invalid or has expired. Send /pti again."); setStage("error"); return; }
        if (res.status === 403) { setError("This chat isn't connected yet. Ask dispatch for a connect code."); setStage("error"); return; }
        if (!res.ok) { setError("Couldn't load your fleet. Try again from the bot."); setStage("error"); return; }
        loadCtx(await res.json());
      } catch { setError("Network error. Try again from the bot."); setStage("error"); }
    };
    if (tok) { tokenRef.current = tok; fetchCtx(); return; }
    // No token → fall back to the Telegram WebApp session.
    let tries = 0;
    const boot = () => {
      const tg = tgApp();
      if (!tg) {
        if (tries++ < 40) { setTimeout(boot, 100); return; }
        setError("Open this from the YourFleet bot in Telegram."); setStage("error"); return;
      }
      try { tg.ready(); tg.expand(); } catch { /* ignore */ }
      initDataRef.current = tg.initData || "";
      if (!initDataRef.current) { setError("Open this from the YourFleet bot in Telegram."); setStage("error"); return; }
      fetchCtx();
    };
    boot();
  }, [loadCtx]);

  const checklist = useMemo(() => ctx?.checklist ?? [], [ctx]);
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
        ...m[key], photos: [...m[key].photos, ...arr],
        urls: [...m[key].urls, ...arr.map((f) => URL.createObjectURL(f))],
      },
    }));
  };

  const advance = (key: string, how: "next" | "skip") => {
    setItem(key, how === "skip" ? { skipped: true, done: true } : { skipped: false, done: true });
    if (idx + 1 < checklist.length) setIdx(idx + 1);
    else setStage("summary");
  };

  const afterLocation = () => setStage(mode === "video" ? "video" : "checklist");

  const shareLocation = () => {
    if (typeof navigator === "undefined" || !navigator.geolocation) { afterLocation(); return; }
    setLocating(true);
    navigator.geolocation.getCurrentPosition(
      (p) => { setLoc({ lat: +p.coords.latitude.toFixed(5), lng: +p.coords.longitude.toFixed(5) }); setLocating(false); afterLocation(); },
      () => { setLocating(false); afterLocation(); },
      { enableHighAccuracy: true, timeout: 10000 });
  };

  const pickVideo = (f: File | null) => {
    if (!f) return;
    if (f.size > MAX_VIDEO_MB * 1_000_000) {
      setError(`That clip is ${(f.size / 1_000_000).toFixed(0)} MB — the limit is ${MAX_VIDEO_MB} MB. Please record a shorter or lower-resolution video.`);
      return;
    }
    setError("");
    setVideo(f);
    setVideoUrl((prev) => { if (prev) URL.revokeObjectURL(prev); return URL.createObjectURL(f); });
  };

  const summary = useMemo(() => {
    const flagged = checklist.filter((c) => items[c.key]?.issue);
    const photos = checklist.reduce((n, c) => n + (items[c.key]?.photos.length ?? 0), 0);
    const skipped = checklist.filter((c) => items[c.key]?.skipped).length;
    return { flagged, photos, skipped };
  }, [checklist, items]);

  // Upload via XHR (not fetch) so we can show real upload progress for the
  // walk-around video, which can be tens of MB over a phone connection.
  const postForm = (fd: FormData) => new Promise<{ result: string; defects: number }>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API}/api/tg/submit`);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) setProgress(Math.round((e.loaded / e.total) * 100));
    };
    // Bytes are all sent; now the server is saving/analyzing — show a spinner, not 100%.
    xhr.upload.onload = () => setProgress(-1);
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try { resolve(JSON.parse(xhr.responseText)); } catch { reject(new Error("bad response")); }
      } else { reject(new Error(`HTTP ${xhr.status}`)); }
    };
    xhr.onerror = () => reject(new Error("network"));
    xhr.send(fd);
  });

  const send = async () => {
    if (!overall || sending) return;
    setSending(true); setError(""); setProgress(0);
    if (isDemo()) {
      setDoneResult({ result: overall === "all_good" ? "pass" : "fail", defects: summary.flagged.length });
      setStage("done"); return;
    }
    try {
      const payloadItems = mode === "video" ? [] : checklist.map((c) => {
        const s = items[c.key];
        const status = s.issue ? "defect" : s.skipped ? "skipped" : "ok";
        return { key: c.key, label: c.label, status, note: s.issue ? s.note : "" };
      });
      const fd = new FormData();
      authFields(fd);
      fd.append("payload", JSON.stringify({
        truck_unit: truckUnit.trim() || null, trailer_unit: trailerUnit.trim() || null, mode,
        driver_name: name.trim() || null, inspection_type: inspType, overall,
        lat: loc?.lat ?? null, lng: loc?.lng ?? null,
        items: payloadItems,
      }));
      if (mode === "video" && video) fd.append("video", video, video.name || "walkaround.mp4");
      if (mode === "photo") {
        checklist.forEach((c) => {
          items[c.key].photos.forEach((f, i) => fd.append("photos", f, `${c.key}__${i}.jpg`));
        });
      }
      const r = await postForm(fd);
      setDoneResult({ result: r.result, defects: r.defects });
      setStage("done");
      setTimeout(() => { try { tgApp()?.close(); } catch { /* ignore */ } }, 3000);
    } catch { setError("Couldn't submit. Please try again."); setSending(false); setProgress(0); }
  };

  // ---- render ----
  const unitLabel = truckUnit.trim();
  const trailerLabel = trailerUnit.trim();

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
        <h1 className="text-xl font-semibold tracking-tight">Let&apos;s run your inspection</h1>
        <p className="mt-1 text-sm rd-muted">Stamped with the time and where you are.</p>

        <p className="mt-5 text-sm font-medium">Which inspection is this?</p>
        <div className="mt-2 grid grid-cols-2 gap-3">
          {([["pre", "Pre-trip", "Before you roll out"], ["post", "Post-trip", "After your run"]] as const).map(([k, t, s]) => {
            const sel = inspType === k;
            return (
              <button key={k} onClick={() => setInspType(k)}
                className="rounded-lg border p-3.5 text-left transition-colors"
                style={{ borderColor: sel ? "var(--rd-primary)" : "var(--rd-border)", background: sel ? "var(--rd-muted)" : "var(--rd-card)" }}>
                <span className="block text-sm font-semibold">{t}</span>
                <span className="mt-0.5 block text-xs rd-muted">{s}</span>
              </button>
            );
          })}
        </div>

        <p className="mt-5 text-sm font-medium">How will you capture it?</p>
        <div className="mt-2 grid grid-cols-2 gap-3">
          {([["photo", "📷 Photos", "A photo of each item"], ["video", "🎥 Video", "One walk-around clip"]] as const).map(([k, t, s]) => {
            const sel = mode === k;
            return (
              <button key={k} onClick={() => setMode(k)}
                className="rounded-lg border p-3.5 text-left transition-colors"
                style={{ borderColor: sel ? "var(--rd-primary)" : "var(--rd-border)", background: sel ? "var(--rd-muted)" : "var(--rd-card)" }}>
                <span className="block text-sm font-semibold">{t}</span>
                <span className="mt-0.5 block text-xs rd-muted">{s}</span>
              </button>
            );
          })}
        </div>

        <p className="mt-5 text-sm font-medium">Your name</p>
        <input className="rd-field mt-2" value={name} onChange={(e) => setName(e.target.value)}
          placeholder="First and last name" />

        <div className="mt-5 grid grid-cols-2 gap-3">
          <div>
            <p className="text-sm font-medium">Truck #</p>
            <input className="rd-field mt-2" value={truckUnit} onChange={(e) => setTruckUnit(e.target.value)}
              list="truck-units" inputMode="text" placeholder="Unit number" />
            <datalist id="truck-units">
              {ctx.trucks.map((t) => <option key={t.id} value={t.unit_number} />)}
            </datalist>
          </div>
          <div>
            <p className="text-sm font-medium">Trailer #</p>
            <input className="rd-field mt-2" value={trailerUnit} onChange={(e) => setTrailerUnit(e.target.value)}
              list="trailer-units" inputMode="text" placeholder="Optional" />
            <datalist id="trailer-units">
              {ctx.trailers.map((t) => <option key={t.id} value={t.unit_number} />)}
            </datalist>
          </div>
        </div>
        <p className="mt-2 text-xs rd-muted">Type your name, truck and trailer — we&apos;ll match them to your fleet and link them up.</p>

        <button className="rd-btn mt-6 w-full" disabled={!name.trim() || !truckUnit.trim()}
          onClick={() => { setIdx(0); setStage("location"); }}>
          Start inspection
        </button>
      </div>
    </Shell>
  );

  if (stage === "location") return (
    <Shell>
      <div className="rd-card p-6 text-center">
        <p className="text-3xl">📍</p>
        <h2 className="mt-3 text-lg font-semibold tracking-tight">Where are you?</h2>
        <p className="mt-1 text-sm rd-muted">One pin, right now, so your office knows where the truck was. Nothing is tracked after this.</p>
        <button className="rd-btn mt-5 w-full" disabled={locating} onClick={shareLocation}>
          {locating ? "Getting location…" : "📍 Share my location"}
        </button>
        <button className="mt-3 w-full text-sm rd-muted" onClick={afterLocation}>Skip</button>
        <button className="mt-1 w-full text-sm rd-muted" onClick={() => setStage("setup")}>← Back</button>
      </div>
    </Shell>
  );

  if (stage === "video") return (
    <Shell>
      <div className="flex items-center justify-between text-xs rd-muted">
        <span>Walk-around video</span>
        <span>#{unitLabel}{trailerLabel ? ` · ⛟ ${trailerLabel}` : ""}</span>
      </div>

      <div className="rd-card mt-2 p-5">
        <h2 className="text-lg font-semibold tracking-tight">Film one walk-around video</h2>
        <p className="mt-1 text-sm rd-muted">
          Record one video — in order — covering these, then upload it here:
        </p>

        <ol className="mt-3 space-y-2">
          {VIDEO_STEPS.map(([t, d], i) => (
            <li key={t} className="flex gap-2.5">
              <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold"
                style={{ background: "var(--rd-muted)", color: "var(--rd-muted-fg)" }}>{i + 1}</span>
              <span className="text-sm"><span className="font-medium">{t}.</span> <span className="rd-muted">{d}</span></span>
            </li>
          ))}
        </ol>

        <p className="mt-4 text-xs rd-muted">Keep it steady and slow — one continuous clip, up to {MAX_VIDEO_MB}&nbsp;MB.</p>

        {videoUrl && (
          <video src={videoUrl} controls playsInline className="mt-3 w-full rounded-lg border" style={{ borderColor: "var(--rd-border)" }} />
        )}

        <label className="rd-btn-outline mt-3 w-full cursor-pointer">
          🎥 {video ? "Choose a different video" : "Upload walk-around video"}
          <input type="file" accept="video/*" className="hidden"
            onChange={(e) => pickVideo(e.target.files?.[0] ?? null)} />
        </label>
        {video && <p className="mt-2 text-center text-xs rd-muted">{video.name} · {(video.size / 1_000_000).toFixed(1)} MB</p>}
        {error && <p className="mt-2 text-sm font-medium" style={{ color: "var(--rd-destructive)" }}>{error}</p>}

        <div className="mt-5 flex gap-2">
          <button className="rd-btn-outline flex-1" onClick={() => setStage("location")}>← Back</button>
          <button className="rd-btn flex-1" disabled={!video} onClick={() => setStage("summary")}>Review</button>
        </div>
        {!video && <p className="mt-2 text-center text-xs rd-muted">Upload your video to continue.</p>}
      </div>
    </Shell>
  );

  if (stage === "checklist" && cur && curState) return (
    <Shell>
      <div className="flex items-center justify-between text-xs rd-muted">
        <span>Step {idx + 1} of {checklist.length}</span>
        <span>#{unitLabel}{trailerLabel ? ` · ⛟ ${trailerLabel}` : ""}</span>
      </div>
      <div className="mt-1.5 h-1.5 overflow-hidden rounded-full" style={{ background: "var(--rd-muted)" }}>
        <div className="h-full rounded-full transition-all" style={{ width: `${(idx / checklist.length) * 100}%`, background: "var(--rd-primary)" }} />
      </div>

      <div className="rd-card mt-4 p-5">
        <h2 className="text-lg font-semibold tracking-tight">{cur.label}</h2>
        <p className="mt-1 text-sm rd-muted">{cur.desc}</p>

        {/* Reference example so the driver knows what a good photo looks like. */}
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={cur.example} alt={`${cur.label} example`} className="mt-3 w-full rounded-lg border"
          style={{ borderColor: "var(--rd-border)" }} />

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
          <button className="rd-btn-outline flex-1"
            onClick={() => { if (idx > 0) setIdx(idx - 1); else setStage("location"); }}>← Back</button>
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
      <h1 className="text-xl font-semibold tracking-tight">Last look</h1>
      <p className="mt-1 text-sm rd-muted">Then it goes to your office.</p>

      <dl className="rd-card rd-divide mt-4 overflow-hidden p-0 text-sm">
        {([
          ["Inspection", `${inspType === "pre" ? "Pre-trip" : "Post-trip"} · ${mode === "video" ? "Video" : "Photos"}`],
          ["Driver", name || "—"],
          ["Truck", unitLabel ? `#${unitLabel}` : "—"],
          ["Trailer", trailerLabel ? `#${trailerLabel}` : "—"],
          ["Location", loc ? "1 pin" : "Not shared"],
          ...(mode === "video"
            ? [["Video", video ? `1 clip · ${(video.size / 1_000_000).toFixed(1)} MB` : "Not attached"]]
            : [["Photos", `${summary.photos}`],
               ["Skipped", `${summary.skipped} step${summary.skipped === 1 ? "" : "s"}`]]),
        ] as [string, string][]).map(([k, v]) => (
          <div key={k} className="flex items-center justify-between px-4 py-2.5">
            <dt className="rd-muted">{k}</dt><dd className="font-medium">{v}</dd>
          </div>
        ))}
      </dl>

      {mode === "photo" && (
        <ul className="rd-card rd-divide mt-3 overflow-hidden p-0">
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
      )}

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
            : { borderColor: "var(--rd-border)", background: "var(--rd-card)" }}>⚠️ Found a problem</button>
      </div>

      {error && <p className="mt-3 text-sm font-medium" style={{ color: "var(--rd-destructive)" }}>{error}</p>}
      <button className="rd-btn mt-5 w-full" disabled={!overall || sending} onClick={send}>
        {!sending ? "Send"
          : progress < 0 ? "Finishing…"
          : progress < 100 ? `Uploading… ${progress}%`
          : "Uploading…"}
      </button>
      {sending && (
        <div className="mt-3">
          <div className="h-2 overflow-hidden rounded-full" style={{ background: "var(--rd-muted)" }}>
            <div className="h-full rounded-full transition-all duration-200"
              style={{ width: progress < 0 ? "100%" : `${progress}%`, background: "var(--rd-primary)" }} />
          </div>
          <p className="mt-2 text-center text-xs rd-muted">
            {progress < 0 ? "Saving your inspection — hold on…"
              : progress < 100 ? `Uploading${mode === "video" ? " your video" : ""}… ${progress}%${video ? ` of ${(video.size / 1_000_000).toFixed(1)} MB` : ""}`
              : "Almost there…"}
          </p>
          <p className="mt-1 text-center text-xs rd-muted">Keep this screen open until it finishes.</p>
        </div>
      )}
      {!overall && !sending && <p className="mt-2 text-center text-xs rd-muted">Answer the question above first.</p>}
      <button className="mt-3 w-full text-sm rd-muted"
        onClick={() => { if (mode === "video") { setStage("video"); } else { setIdx(checklist.length - 1); setStage("checklist"); } }}>
        ← Back
      </button>
    </Shell>
  );

  if (stage === "done") return (
    <Shell>
      <div className="rd-card p-8 text-center">
        <p className="text-5xl">{doneResult?.result === "pass" ? "✅" : "⚠️"}</p>
        <p className="mt-3 text-lg font-semibold tracking-tight">Inspection sent</p>
        <p className="mt-1 text-sm rd-muted">
          {doneResult?.result === "pass" ? "All good — safe travels! Your group can see this."
            : `${doneResult?.defects} issue(s) reported. Dispatch has been notified.`}
        </p>
      </div>
    </Shell>
  );

  return null;
}

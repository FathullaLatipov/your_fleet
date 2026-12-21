"use client";

import { useEffect, useRef, useState } from "react";

/* One calendar for a from–to range: click the first day, then the last day;
   every day in between is highlighted. Dates are YYYY-MM-DD strings. */

const pad = (n: number) => String(n).padStart(2, "0");
const iso = (y: number, m: number, d: number) => `${y}-${pad(m + 1)}-${pad(d)}`;
const WEEKDAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
const MONTHS = ["January", "February", "March", "April", "May", "June", "July",
                "August", "September", "October", "November", "December"];

function pretty(s: string): string {
  const [y, m, d] = s.split("-").map(Number);
  return `${MONTHS[m - 1].slice(0, 3)} ${d}, ${y}`;
}

export function DateRangePicker({ from, to, max, onChange }: {
  from: string;
  to: string;
  max?: string;                                   // last selectable day
  onChange: (from: string, to: string) => void;   // called once both ends are picked
}) {
  const [open, setOpen] = useState(false);
  const [anchor, setAnchor] = useState<string | null>(null);   // first click, waiting for the second
  const [hover, setHover] = useState<string | null>(null);
  const seed = (to || from || iso(new Date().getFullYear(), new Date().getMonth(), 1)).split("-").map(Number);
  const [view, setView] = useState({ y: seed[0], m: seed[1] - 1 });
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const close = () => { setOpen(false); setAnchor(null); setHover(null); };
    const onDown = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) close();
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") close(); };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  function toggle() {
    if (!open) {
      const [y, m] = (to || from).split("-").map(Number);
      if (y && m) setView({ y, m: m - 1 });
    }
    setAnchor(null);
    setHover(null);
    setOpen(!open);
  }

  function pick(day: string) {
    if (anchor === null) {
      setAnchor(day);
      return;
    }
    const [a, b] = anchor <= day ? [anchor, day] : [day, anchor];
    onChange(a, b);
    setAnchor(null);
    setHover(null);
    setOpen(false);
  }

  // What to paint: the range being picked (first click + hover), else the saved one.
  let lo = from, hi = to;
  if (anchor !== null) {
    const other = hover ?? anchor;
    [lo, hi] = anchor <= other ? [anchor, other] : [other, anchor];
  }

  const first = new Date(view.y, view.m, 1);
  const lead = (first.getDay() + 6) % 7;                    // Monday-first
  const days = new Date(view.y, view.m + 1, 0).getDate();
  const cells: (string | null)[] = [
    ...Array<null>(lead).fill(null),
    ...Array.from({ length: days }, (_, i) => iso(view.y, view.m, i + 1)),
  ];
  const step = (n: number) => {
    const d = new Date(view.y, view.m + n, 1);
    setView({ y: d.getFullYear(), m: d.getMonth() });
  };
  const nextMonth = new Date(view.y, view.m + 1, 1);
  const nextBlocked = !!max && iso(nextMonth.getFullYear(), nextMonth.getMonth(), 1) > max;

  return (
    <div ref={box} className="relative">
      <button type="button" onClick={toggle} aria-haspopup="dialog" aria-expanded={open}
              className="field !w-auto !py-1.5 text-left text-sm">
        {from && to ? `${pretty(from)} – ${pretty(to)}` : "Pick dates"}
      </button>
      {open && (
        <div role="dialog" aria-label="Choose a date range"
             className="absolute left-0 z-30 mt-1 w-[272px] rounded-xl border border-line bg-panel p-3 shadow-lg">
          <div className="mb-2 flex items-center justify-between">
            <button type="button" onClick={() => step(-1)} aria-label="Previous month"
                    className="rounded-md px-2 py-1 text-steel hover:bg-mist">‹</button>
            <span className="text-sm font-semibold text-ink">{MONTHS[view.m]} {view.y}</span>
            <button type="button" onClick={() => step(1)} aria-label="Next month" disabled={nextBlocked}
                    className="rounded-md px-2 py-1 text-steel hover:bg-mist disabled:opacity-30">›</button>
          </div>
          <div className="grid grid-cols-7 text-center text-[11px] font-medium text-faint">
            {WEEKDAYS.map((w) => <span key={w} className="py-1">{w}</span>)}
          </div>
          <div className="grid grid-cols-7 gap-y-0.5" onMouseLeave={() => setHover(null)}>
            {cells.map((day, i) => {
              if (day === null) return <span key={`e${i}`} />;
              const disabled = !!max && day > max;
              const inRange = !!lo && !!hi && day >= lo && day <= hi;
              const isEnd = inRange && (day === lo || day === hi);
              const cls = disabled ? "text-faint/50 cursor-not-allowed"
                : isEnd ? "bg-blue-600 text-white font-semibold"
                : inRange ? "bg-blue-100 text-blue-900"
                : "text-ink hover:bg-mist";
              const round = !inRange ? "rounded-md"
                : `${day === lo ? "rounded-l-md" : ""} ${day === hi ? "rounded-r-md" : ""}`;
              return (
                <button key={day} type="button" disabled={disabled}
                        aria-label={pretty(day)} aria-pressed={inRange}
                        onClick={() => pick(day)}
                        onMouseEnter={() => anchor !== null && setHover(day)}
                        className={`h-8 text-sm ${round} ${cls}`}>
                  {Number(day.slice(8))}
                </button>
              );
            })}
          </div>
          <p className="mt-2 text-xs text-steel">
            {anchor === null ? "Click the first day, then the last day."
              : `From ${pretty(anchor)} — now click the last day.`}
          </p>
        </div>
      )}
    </div>
  );
}

"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { Loader } from "@/components/Loader";
import { type RcLine, finishRcLineConnect } from "@/lib/ringcentral";

/* RingCentral sends the user back here after "Connect with RingCentral" with
   ?code&state (or ?error). The code is single-use and expires in 60 s, so it is
   exchanged immediately — no extra click. The code and state are never logged
   or rendered, and they're wiped from the address bar once read. */

type Phase =
  | { kind: "working" }
  | { kind: "ok"; line: RcLine }
  | { kind: "error"; message: string };

type Query =
  | { kind: "exchange"; code: string; state: string }
  | { kind: "denied"; message: string };

/* One exchange per OAuth attempt (state is unique per attempt): React's dev
   double-run of effects must not spend the single-use code twice. */
const exchanges = new Map<string, Promise<RcLine>>();

function exchangeOnce(code: string, state: string): Promise<RcLine> {
  let p = exchanges.get(state);
  if (!p) {
    p = finishRcLineConnect(code, state);
    exchanges.set(state, p);
  }
  return p;
}

function readQuery(): Query {
  const q = new URLSearchParams(window.location.search);
  const error = q.get("error");
  if (error) {
    if (error === "access_denied") {
      return { kind: "denied", message: "RingCentral sign-in was cancelled. Nothing was changed." };
    }
    // Shown as plain text, trimmed — it comes from the URL, not from us.
    const desc = (q.get("error_description") ?? "").replace(/\s+/g, " ").trim().slice(0, 200);
    return {
      kind: "denied",
      message: desc ? `RingCentral didn't complete the sign-in: ${desc}` : "RingCentral didn't complete the sign-in.",
    };
  }
  const code = q.get("code");
  const state = q.get("state");
  if (!code || !state) {
    return {
      kind: "denied",
      message: "This sign-in link is incomplete or was already used. Start again from Profile.",
    };
  }
  return { kind: "exchange", code, state };
}

function CallbackInner() {
  const router = useRouter();
  const [phase, setPhase] = useState<Phase>({ kind: "working" });
  const query = useRef<Query | null>(null);

  useEffect(() => {
    // Read once, then drop code/state from the URL and history entry.
    if (!query.current) {
      query.current = readQuery();
      if (window.location.search) window.history.replaceState(null, "", window.location.pathname);
    }
    const q = query.current;
    if (q.kind === "denied") {
      setPhase({ kind: "error", message: q.message });
      return;
    }
    let alive = true;
    exchangeOnce(q.code, q.state)
      .then((line) => {
        if (!alive) return;
        if (line.status === "connected") setPhase({ kind: "ok", line });
        else setPhase({ kind: "error", message: line.last_error || "RingCentral didn't return a usable line." });
      })
      .catch((e) => {
        if (alive) setPhase({ kind: "error", message: e instanceof Error ? e.message : "Couldn't connect RingCentral" });
      });
    return () => { alive = false; };
  }, []);

  // On success, head back to Profile on our own after a moment.
  useEffect(() => {
    if (phase.kind !== "ok") return;
    const t = setTimeout(() => router.replace("/profile"), 2000);
    return () => clearTimeout(t);
  }, [phase.kind, router]);

  return (
    <div className="mx-auto max-w-lg px-4 py-10 sm:px-6">
      <section className="card p-6 text-center">
        {phase.kind === "working" ? (
          <>
            <Loader label="Connecting RingCentral" className="min-h-[6rem]" />
            <p className="text-sm text-steel">Connecting your RingCentral line…</p>
          </>
        ) : phase.kind === "ok" ? (
          <>
            <span className="inline-block rounded-full bg-pine-wash px-2.5 py-0.5 text-xs font-semibold text-pine">
              Connected
            </span>
            <h2 className="mt-3 text-lg font-bold">
              RingCentral connected
              {phase.line.phone_last4 && (
                <> — calls go out from <span className="font-mono">••••{phase.line.phone_last4}</span></>
              )}
            </h2>
            {phase.line.device_name && <p className="mt-0.5 text-sm text-steel">{phase.line.device_name}</p>}
            <p className="mt-1 text-sm text-steel">AI calls to repair shops will use this line. Taking you back to Profile…</p>
            <Link href="/profile" replace className="btn mt-5 !py-2 text-sm">Back to Profile</Link>
          </>
        ) : (
          <>
            <span className="inline-block rounded-full bg-danger-wash px-2.5 py-0.5 text-xs font-semibold text-danger">
              Not connected
            </span>
            <h2 className="mt-3 text-lg font-bold">Couldn&apos;t connect RingCentral</h2>
            <p className="mt-1 text-sm font-medium text-danger">{phase.message}</p>
            <Link href="/profile" replace className="btn-quiet mt-5 !py-2 text-sm">Back to Profile</Link>
          </>
        )}
      </section>
    </div>
  );
}

export default function RingCentralCallbackPage() {
  return (
    <AppShell title="RingCentral">
      <CallbackInner />
    </AppShell>
  );
}

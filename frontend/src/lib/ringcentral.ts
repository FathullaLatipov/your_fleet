// RingCentral Embeddable click-to-call. The phone is a ready-made widget that
// RingCentral hosts; it carries its own softphone (WebRTC), dialer and call
// log, and signs each user into THEIR own RingCentral account. We never store
// a token for it — we only load the widget and ask it to place calls.
//
// It is loaded lazily: nothing is fetched until the user turns the phone on in
// Profile → Integrations (or taps a Call button), so visitors who don't use it
// never pull a third-party script.

import { api } from "./api";

const ENABLED_KEY = "yf_rc_phone";
const ADAPTER_ID = "rc-embeddable-adapter";
export const RC_CHANGE_EVENT = "yf-rc-change";

export function rcClientId(): string {
  return process.env.NEXT_PUBLIC_RINGCENTRAL_CLIENT_ID ?? "";
}

export function rcPhoneEnabled(): boolean {
  try {
    return localStorage.getItem(ENABLED_KEY) === "1";
  } catch {
    return false;
  }
}

export function setRcPhoneEnabled(on: boolean): void {
  try {
    if (on) localStorage.setItem(ENABLED_KEY, "1");
    else localStorage.removeItem(ENABLED_KEY);
  } catch {
    /* storage unavailable — the widget just won't persist across reloads */
  }
  try {
    window.dispatchEvent(new Event(RC_CHANGE_EVENT));
  } catch {
    /* no window (SSR) */
  }
}

// Keep a leading + and digits only — what RingCentral expects for dialing.
export function normalizePhone(raw: string): string {
  const s = (raw || "").trim();
  const plus = s.startsWith("+") ? "+" : "";
  return plus + s.replace(/\D/g, "");
}

function adapterSrc(): string {
  const base =
    "https://apps.ringcentral.com/integration/ringcentral-embeddable/latest/adapter.js";
  const p = new URLSearchParams({
    defaultCallWith: "browser", // place calls through the in-browser softphone
    appServer: "https://platform.ringcentral.com",
  });
  const cid = rcClientId();
  if (cid) p.set("clientId", cid); // our own app; omitted → RingCentral demo app
  return `${base}?${p.toString()}`;
}

// Inject the Embeddable adapter once; it appends its own floating phone iframe.
export function ensureRcWidget(): void {
  if (typeof document === "undefined") return;
  if (document.getElementById(ADAPTER_ID)) return;
  const s = document.createElement("script");
  s.id = ADAPTER_ID;
  s.src = adapterSrc();
  s.async = true;
  (document.body || document.documentElement).appendChild(s);
}

interface RCAdapterWindow extends Window {
  RCAdapter?: { clickToCall?: (num: string, start?: boolean) => void };
}

// Place a click-to-call. Loads the widget if needed, then dials once it's
// ready (the adapter can take a moment to boot). Returns false only when there
// is no number to dial.
export function rcCall(rawNumber: string): boolean {
  const number = normalizePhone(rawNumber);
  if (!number) return false;
  ensureRcWidget();

  let tries = 0;
  const attempt = () => {
    const w = window as RCAdapterWindow;
    if (w.RCAdapter?.clickToCall) {
      w.RCAdapter.clickToCall(number, true);
      return;
    }
    const frame = document.querySelector<HTMLIFrameElement>(
      "#rc-widget-adapter-frame",
    );
    if (frame?.contentWindow) {
      frame.contentWindow.postMessage(
        { type: "rc-adapter-new-call", phoneNumber: number, toCall: true },
        "*",
      );
      return;
    }
    if (tries++ < 40) setTimeout(attempt, 250); // wait up to ~10s for boot
  };
  attempt();
  return true;
}

/* ---- AI shop-calling line (per carrier, "Sign in with RingCentral") ------
   Separate from the Embeddable phone above: here the carrier signs into their
   own RingCentral once and the server pulls the SIP details of their Existing
   Phone device, so AI calls to shops go out from THEIR number. The browser
   never sees those SIP details — only the masked summary below. */


export interface RcLine {
  configured: boolean; // false → RingCentral sign-in isn't set up on this server
  status: "connected" | "error" | "disconnected";
  device_name: string | null;
  phone_last4: string | null;
  last_error: string | null;
  connected_at: string | null;
}

export function getRcLine(): Promise<RcLine> {
  return api<RcLine>("/api/integrations/ringcentral/line");
}

/* Starts the RingCentral sign-in: asks the server for the authorize URL, then
   leaves the app for RingCentral. Resolves only if navigation didn't happen. */
export async function startRcLineConnect(): Promise<void> {
  const { authorize_url } = await api<{ authorize_url: string }>(
    "/api/integrations/ringcentral/oauth/start",
    { method: "POST" },
  );
  if (typeof authorize_url !== "string" || !authorize_url.startsWith("https://")) {
    throw new Error("RingCentral sign-in isn't available right now");
  }
  window.location.href = authorize_url;
}

/* Finishes the sign-in on the callback page. The code is single-use and lives
   60 s, so this is called right away; it must never be logged or shown. */
export function finishRcLineConnect(code: string, state: string): Promise<RcLine> {
  return api<RcLine>("/api/integrations/ringcentral/oauth/callback", {
    method: "POST",
    body: { code, state },
  });
}

export function disconnectRcLine(): Promise<void> {
  return api<void>("/api/integrations/ringcentral/line", { method: "DELETE" });
}

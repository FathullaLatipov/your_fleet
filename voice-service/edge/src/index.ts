import http from "node:http";
import { EventEmitter } from "node:events";
import Softphone from "ringcentral-softphone";
import WebSocket from "ws";
import { attachBridge } from "./bridge.ts";
import { DialGate, type StartCall } from "./dial.ts";
import { LineCache } from "./lines.ts";
import { authorizeDial, type SipInfo } from "./validate.ts";

const env = (k: string) => {
  const v = process.env[k];
  if (!v) throw new Error(`missing env ${k}`);
  return v;
};
const CALL_TIMEOUT_MS = 10 * 60 * 1000;
const SIP_ENV = {
  domain: "SIP_INFO_DOMAIN",
  outboundProxy: "SIP_INFO_OUTBOUND_PROXY",
  username: "SIP_INFO_USERNAME",
  password: "SIP_INFO_PASSWORD",
  authorizationId: "SIP_INFO_AUTHORIZATION_ID",
} as const;

/** The env default line: all five SIP_INFO_* set, else none (per-call lines only). */
function defaultSipFromEnv(): SipInfo | null {
  const entries = Object.entries(SIP_ENV).map(([k, name]) => [k, process.env[name] ?? ""] as const);
  const set = entries.filter(([, v]) => v !== "").length;
  if (set === 0) {
    console.log("no default sip line (SIP_INFO_* not set): per-call lines only");
    return null;
  }
  if (set < entries.length) {
    console.error("SIP_INFO_* incomplete: no default sip line (per-call lines only)");
    return null;
  }
  return Object.fromEntries(entries) as SipInfo;
}

async function main() {
  const wsBase = env("VOICE_SERVICE_WS").replace(/\/$/, "");
  const token = env("VOICE_SERVICE_TOKEN");

  const lines = new LineCache<Softphone>({
    create: (sip) => new Softphone({ ...sip, codec: "PCMU/8000" }),
    log: (m) => console.log(m),
  });
  const defaultSip = defaultSipFromEnv();
  if (defaultSip) await lines.setDefault(defaultSip); // logs "sip registered"; failure is not fatal

  const startCall: StartCall<Softphone> = async ({ call_id: callId, phone }, line, done) => {
    const ws = new WebSocket(`${wsBase}/stream?call_id=${encodeURIComponent(callId)}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    await new Promise<void>((res, rej) => { ws.once("open", () => res()); ws.once("error", rej); });
    ws.on("error", () => {});
    const log = (m: string) => console.log(m);
    let cs: any;
    try {
      cs = await line.softphone.call(phone);
    } catch (e: any) {
      console.error(`softphone.call failed call_id=${callId}: ${e?.name ?? "Error"}`);
      // Dial failed outright: still start+stop so Python finalizes (no_answer).
      const fake: any = new EventEmitter();
      fake.streamAudio = () => { throw new Error("no call"); };
      fake.hangup = () => {};
      attachBridge({ callSession: fake, ws: ws as any, callId, log });
      fake.emit("disposed");
      done();
      return;
    }
    const bridge = attachBridge({ callSession: cs, ws: ws as any, callId, log });
    const timer = setTimeout(() => {
      try { cs.hangup(); } catch {}
      bridge.finish(); // force stop+close even if the SDK never disposes
      done();
    }, CALL_TIMEOUT_MS);
    cs.once("disposed", () => { clearTimeout(timer); done(); });
  };

  const gate = new DialGate<Softphone>(lines, startCall, (m) => console.log(m));

  const server = http.createServer((req, res) => {
    if (req.method !== "POST" || req.url !== "/dial") { res.writeHead(404).end(); return; }
    if (!authorizeDial(req.headers.authorization, token)) { res.writeHead(401).end(); return; }
    let body = "";
    req.on("data", (c) => { body += c; if (body.length > 8192) req.destroy(); });
    req.on("end", () => {
      let p: unknown;
      try { p = JSON.parse(body); } catch { res.writeHead(400).end(); return; }
      gate.admit(p).then(
        (status) => {
          if (status === 202) {
            res.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ accepted: true }));
          } else {
            res.writeHead(status).end();
          }
        },
        (e) => { console.error(`dial admit failed: ${e?.name ?? "Error"}`); res.writeHead(500).end(); },
      );
    });
  });
  server.listen(Number(process.env.EDGE_PORT || 8787), process.env.EDGE_HOST || "127.0.0.1");

  const shutdown = () => { try { lines.revokeAll(); } catch {} process.exit(0); };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
}

main().catch((e) => { console.error(e?.message); process.exit(1); });

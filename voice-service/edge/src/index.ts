import http from "node:http";
import Softphone from "ringcentral-softphone";
import WebSocket from "ws";
import { attachBridge } from "./bridge.ts";

const env = (k: string) => {
  const v = process.env[k];
  if (!v) throw new Error(`missing env ${k}`);
  return v;
};
const CALL_TIMEOUT_MS = 10 * 60 * 1000;

async function main() {
  const wsBase = env("VOICE_SERVICE_WS").replace(/\/$/, "");
  const token = env("VOICE_SERVICE_TOKEN");
  const softphone = new Softphone({
    domain: env("SIP_INFO_DOMAIN"),
    outboundProxy: env("SIP_INFO_OUTBOUND_PROXY"),
    username: env("SIP_INFO_USERNAME"),
    password: env("SIP_INFO_PASSWORD"),
    authorizationId: env("SIP_INFO_AUTHORIZATION_ID"),
    codec: "PCMU/8000",
  } as any);
  await softphone.register();
  console.log("sip registered");

  let busy = false;

  const dial = async (callId: string, phone: string) => {
    const ws = new WebSocket(`${wsBase}/stream?call_id=${encodeURIComponent(callId)}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    await new Promise<void>((res, rej) => { ws.once("open", () => res()); ws.once("error", rej); });
    ws.on("error", () => {});
    const log = (m: string) => console.log(m);
    let cs: any;
    try {
      cs = await softphone.call(phone);
    } catch {
      // Dial failed outright: still start+stop so Python finalizes (no_answer).
      const fake: any = new (await import("node:events")).EventEmitter();
      fake.streamAudio = () => { throw new Error("no call"); };
      fake.hangup = () => {};
      attachBridge({ callSession: fake, ws: ws as any, callId, log });
      fake.emit("disposed");
      busy = false;
      return;
    }
    const timer = setTimeout(() => { try { cs.hangup(); } catch {} }, CALL_TIMEOUT_MS);
    cs.once("disposed", () => { clearTimeout(timer); busy = false; });
    attachBridge({ callSession: cs, ws: ws as any, callId, log });
  };

  const server = http.createServer((req, res) => {
    if (req.method !== "POST" || req.url !== "/dial") { res.writeHead(404).end(); return; }
    let body = "";
    req.on("data", (c) => { body += c; if (body.length > 4096) req.destroy(); });
    req.on("end", () => {
      let p: any;
      try { p = JSON.parse(body); } catch { res.writeHead(400).end(); return; }
      if (typeof p?.call_id !== "string" || typeof p?.phone !== "string") { res.writeHead(400).end(); return; }
      if (busy) { res.writeHead(409).end(); return; }
      busy = true;
      console.log(`dial call_id=${p.call_id}`);
      dial(p.call_id, p.phone).catch((e) => { busy = false; console.error(`dial failed call_id=${p.call_id}: ${e?.message}`); });
      res.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ accepted: true }));
    });
  });
  server.listen(Number(process.env.EDGE_PORT || 8787));

  process.on("SIGINT", () => { try { softphone.revoke(); } catch {} process.exit(0); });
}

main().catch((e) => { console.error(e?.message); process.exit(1); });

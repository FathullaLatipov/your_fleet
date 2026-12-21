import http from "node:http";
import { EventEmitter } from "node:events";
import Softphone from "ringcentral-softphone";
import WebSocket from "ws";
import { attachBridge } from "./bridge.ts";
import { authorizeDial, validateDialBody } from "./validate.ts";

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
    } catch (e: any) {
      console.error(`softphone.call failed call_id=${callId}: ${e?.name ?? "Error"}`);
      // Dial failed outright: still start+stop so Python finalizes (no_answer).
      const fake: any = new EventEmitter();
      fake.streamAudio = () => { throw new Error("no call"); };
      fake.hangup = () => {};
      attachBridge({ callSession: fake, ws: ws as any, callId, log });
      fake.emit("disposed");
      busy = false;
      return;
    }
    const bridge = attachBridge({ callSession: cs, ws: ws as any, callId, log });
    const timer = setTimeout(() => {
      try { cs.hangup(); } catch {}
      bridge.finish(); // force stop+close even if the SDK never disposes
      busy = false;
    }, CALL_TIMEOUT_MS);
    cs.once("disposed", () => { clearTimeout(timer); busy = false; });
  };

  const server = http.createServer((req, res) => {
    if (req.method !== "POST" || req.url !== "/dial") { res.writeHead(404).end(); return; }
    if (!authorizeDial(req.headers.authorization, token)) { res.writeHead(401).end(); return; }
    let body = "";
    req.on("data", (c) => { body += c; if (body.length > 4096) req.destroy(); });
    req.on("end", () => {
      let p: any;
      try { p = JSON.parse(body); } catch { res.writeHead(400).end(); return; }
      const v = validateDialBody(p);
      if (!v) { res.writeHead(400).end(); return; }
      if (busy) { res.writeHead(409).end(); return; }
      busy = true;
      console.log(`dial call_id=${v.call_id}`);
      dial(v.call_id, v.phone).catch((e) => { busy = false; console.error(`dial failed call_id=${v.call_id}: ${e?.name ?? "Error"}`); });
      res.writeHead(202, { "content-type": "application/json" }).end(JSON.stringify({ accepted: true }));
    });
  });
  server.listen(Number(process.env.EDGE_PORT || 8787), process.env.EDGE_HOST || "127.0.0.1");

  process.on("SIGINT", () => { try { softphone.revoke(); } catch {} process.exit(0); });
}

main().catch((e) => { console.error(e?.message); process.exit(1); });

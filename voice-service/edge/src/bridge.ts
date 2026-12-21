// SDK-free RingCentral <-> Twilio-shape bridge. Everything is injected.
import type { EventEmitter } from "node:events";

export interface Streamer {
  once(ev: "finished", cb: () => void): unknown;
  stop(): void;
}
export interface CallSessionLike extends EventEmitter {
  streamAudio(buf: Buffer): Streamer;
  hangup(): Promise<unknown> | unknown;
}
export interface WsLike extends EventEmitter {
  send(data: string): void;
  close(): void;
}

export interface BridgeOptions {
  callSession: CallSessionLike;
  ws: WsLike;
  callId: string;
  log?: (msg: string) => void;
}

export function attachBridge({ callSession: cs, ws, callId, log = () => {} }: BridgeOptions) {
  let streamer: Streamer | null = null;
  let buffer: Buffer[] = [];
  let pendingMark: string | null = null;
  let done = false;
  let sipStatus: number | undefined;

  const send = (o: object) => {
    try { ws.send(JSON.stringify(o)); } catch { /* ws gone */ }
  };

  const finish = () => {
    if (done) return;
    done = true;
    try { streamer?.stop(); } catch { log(`call ${callId} stop failed`); }
    streamer = null; buffer = []; pendingMark = null;
    send(sipStatus !== undefined ? { event: "stop", sipStatus } : { event: "stop" });
    ws.close();
    log(`call ${callId} ended`);
  };

  // Twilio-shape start (sent for every dial, answered or not)
  send({ event: "start", start: { streamSid: `MZ${callId}`, callSid: `CA${callId}`, customParameters: { call_id: callId } } });

  cs.on("audio", (buf: Buffer) => {
    if (done) return;
    send({ event: "media", media: { payload: buf.toString("base64"), track: "inbound" } });
  });
  cs.on("non2xxResponse", (r: { statusCode?: number }) => {
    sipStatus = r?.statusCode;
    finish();
  });
  cs.on("disposed", finish);

  ws.on("message", (raw: unknown) => {
    if (done) return;
    let m: any;
    try { m = JSON.parse(String(raw)); } catch { return; }
    switch (m?.event) {
      case "media":
        if (m.media?.payload) buffer.push(Buffer.from(m.media.payload, "base64"));
        break;
      case "mark": {
        const name = m.mark?.name;
        if (typeof name !== "string") break;
        const buf = Buffer.concat(buffer);
        buffer = [];
        if (buf.length === 0) { send({ event: "mark", mark: { name } }); break; }
        if (streamer) { // never let a 2nd streamAudio throw
          try { streamer.stop(); } catch { /* ignore */ }
          streamer = null;
        }
        pendingMark = name;
        let s: Streamer;
        try {
          s = cs.streamAudio(buf);
        } catch {
          log(`call ${callId} streamAudio failed`);
          streamer = null; pendingMark = null;
          send({ event: "mark", mark: { name } }); // let Python's turn complete
          break;
        }
        streamer = s;
        s.once("finished", () => {
          if (streamer !== s || pendingMark !== name) return; // cleared meanwhile
          streamer = null; pendingMark = null;
          send({ event: "mark", mark: { name } });
        });
        break;
      }
      case "clear":
        try { streamer?.stop(); } catch { /* ignore */ }
        streamer = null; buffer = []; pendingMark = null;
        break;
    }
  });
  ws.on("close", () => {
    if (done) return;
    done = true;
    try { streamer?.stop(); } catch { /* ignore */ }
    try { Promise.resolve(cs.hangup()).catch(() => {}); } catch { /* ignore */ }
  });
  return { finish };
}

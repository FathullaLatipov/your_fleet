import { test } from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { attachBridge } from "../src/bridge.ts";

class FakeStreamer extends EventEmitter {
  stopped = false;
  stop() { this.stopped = true; }
}
class FakeCall extends EventEmitter {
  streamers: FakeStreamer[] = [];
  played: Buffer[] = [];
  hungUp = false;
  streamAudio(buf: Buffer) {
    const s = new FakeStreamer();
    this.played.push(buf);
    this.streamers.push(s);
    return s;
  }
  async hangup() { this.hungUp = true; }
}
class FakeWs extends EventEmitter {
  sent: any[] = [];
  closed = false;
  send(d: string) { this.sent.push(JSON.parse(d)); }
  close() { this.closed = true; }
}
const setup = () => {
  const cs = new FakeCall(), ws = new FakeWs();
  attachBridge({ callSession: cs, ws, callId: "c1" });
  return { cs, ws };
};
const msg = (ws: FakeWs, o: object) => ws.emit("message", JSON.stringify(o));
const b64 = (b: Buffer) => b.toString("base64");

test("(a) audio -> inbound media frame", () => {
  const { cs, ws } = setup();
  cs.emit("audio", Buffer.from([1, 2, 3]));
  assert.deepEqual(ws.sent.at(-1), { event: "media", media: { payload: b64(Buffer.from([1, 2, 3])), track: "inbound" } });
});

test("(b) media buffered, flushed via ONE streamAudio on mark", () => {
  const { cs, ws } = setup();
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([1, 2])) } });
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([3])) } });
  assert.equal(cs.played.length, 0);
  msg(ws, { event: "mark", mark: { name: "turn-1" } });
  assert.equal(cs.played.length, 1);
  assert.deepEqual(cs.played[0], Buffer.from([1, 2, 3]));
});

test("(c) finished -> mark echo with same name", () => {
  const { cs, ws } = setup();
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([9])) } });
  msg(ws, { event: "mark", mark: { name: "turn-7" } });
  assert.equal(ws.sent.filter((f) => f.event === "mark").length, 0);
  cs.streamers[0].emit("finished");
  assert.deepEqual(ws.sent.at(-1), { event: "mark", mark: { name: "turn-7" } });
});

test("(d) clear stops streamer, drops buffer and pending mark", () => {
  const { cs, ws } = setup();
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([9])) } });
  msg(ws, { event: "mark", mark: { name: "turn-1" } });
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([5])) } });
  msg(ws, { event: "clear" });
  assert.equal(cs.streamers[0].stopped, true);
  cs.streamers[0].emit("finished");
  assert.equal(ws.sent.filter((f) => f.event === "mark").length, 0);
  msg(ws, { event: "mark", mark: { name: "turn-2" } }); // empty buffer
  assert.equal(cs.played.length, 1);
});

test("(e) disposed -> stop then close", () => {
  const { cs, ws } = setup();
  cs.emit("disposed");
  assert.equal(ws.sent.at(-1).event, "stop");
  assert.equal(ws.closed, true);
});

test("(e2) non2xxResponse -> stop with status hint, then close once", () => {
  const { cs, ws } = setup();
  cs.emit("non2xxResponse", { statusCode: 486, reasonPhrase: "Busy" });
  cs.emit("disposed");
  const stops = ws.sent.filter((f) => f.event === "stop");
  assert.equal(stops.length, 1);
  assert.equal(stops[0].sipStatus, 486);
  assert.equal(ws.closed, true);
});

test("ws close hangs up the call", () => {
  const { cs, ws } = setup();
  ws.emit("close");
  assert.equal(cs.hungUp, true);
});

test("streamAudio throwing does not crash; mark still echoed; state cleared", () => {
  const cs = new FakeCall(), ws = new FakeWs();
  cs.streamAudio = () => { throw new Error("busy"); };
  attachBridge({ callSession: cs, ws, callId: "c1" });
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([1])) } });
  assert.doesNotThrow(() => msg(ws, { event: "mark", mark: { name: "turn-3" } }));
  assert.deepEqual(ws.sent.at(-1), { event: "mark", mark: { name: "turn-3" } });
});

test("mark while streamer active stops old streamer, no throw", () => {
  const { cs, ws } = setup();
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([1])) } });
  msg(ws, { event: "mark", mark: { name: "turn-1" } });
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([2])) } });
  assert.doesNotThrow(() => msg(ws, { event: "mark", mark: { name: "turn-2" } }));
  assert.equal(cs.streamers[0].stopped, true);
  cs.streamers[0].emit("finished"); // stale, must not echo
  cs.streamers[1].emit("finished");
  const marks = ws.sent.filter((f) => f.event === "mark");
  assert.deepEqual(marks.map((m) => m.mark.name), ["turn-2"]);
});

test("throwing stop()/hangup() cannot skip stop frame or crash", () => {
  const { cs, ws } = setup();
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([1])) } });
  msg(ws, { event: "mark", mark: { name: "turn-1" } });
  cs.streamers[0].stop = () => { throw new Error("x"); };
  cs.emit("disposed");
  assert.equal(ws.sent.at(-1).event, "stop");
  assert.equal(ws.closed, true);
  const cs2 = new FakeCall(), ws2 = new FakeWs();
  cs2.hangup = (() => { throw new Error("y"); }) as any;
  attachBridge({ callSession: cs2, ws: ws2, callId: "c2" });
  assert.doesNotThrow(() => ws2.emit("close"));
});

test("start frame shape carries call_id", () => {
  const { ws } = setup();
  const s = ws.sent[0];
  assert.equal(s.event, "start");
  assert.equal(s.start.customParameters.call_id, "c1");
  assert.ok(s.start.streamSid && s.start.callSid);
});

test("empty-buffer mark echoed immediately", () => {
  const { cs, ws } = setup();
  msg(ws, { event: "mark", mark: { name: "turn-4" } });
  assert.equal(cs.played.length, 0);
  assert.deepEqual(ws.sent.at(-1), { event: "mark", mark: { name: "turn-4" } });
});

test("ws close stops streamer and hangs up", () => {
  const { cs, ws } = setup();
  msg(ws, { event: "media", media: { payload: b64(Buffer.from([1])) } });
  msg(ws, { event: "mark", mark: { name: "turn-1" } });
  ws.emit("close");
  assert.equal(cs.streamers[0].stopped, true);
  assert.equal(cs.hungUp, true);
});

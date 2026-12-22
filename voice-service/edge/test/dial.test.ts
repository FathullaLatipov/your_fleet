import { test } from "node:test";
import assert from "node:assert/strict";
import { DialGate } from "../src/dial.ts";
import { LineCache, type Line } from "../src/lines.ts";
import type { DialRequest, SipInfo } from "../src/validate.ts";

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

const SIP: SipInfo = {
  domain: "sip.ringcentral.com",
  outboundProxy: "sip20.ringcentral.com:5096",
  username: "16505550123",
  password: "user-SECRET-pw",
  authorizationId: "802398123",
};
const BODY = { call_id: "c1", phone: "+15551234567" };

class FakePhone {
  revoked = false;
  release?: () => void;
  constructor(public sip: SipInfo, private behavior: "ok" | "fail" | "deferred") {}
  register() {
    if (this.behavior === "fail") return Promise.reject(new Error("nope"));
    if (this.behavior === "deferred") return new Promise<void>((r) => { this.release = r; });
    return Promise.resolve();
  }
  revoke() { this.revoked = true; }
}

function setup(behaviors: Array<"ok" | "fail" | "deferred"> = [], start?: (r: DialRequest, l: Line<FakePhone>, done: () => void) => Promise<void>) {
  const created: FakePhone[] = [];
  const logs: string[] = [];
  const lines = new LineCache<FakePhone>({
    create: (sip) => { const p = new FakePhone(sip, behaviors[created.length] ?? "ok"); created.push(p); return p; },
    idleMs: 40,
    registerTimeoutMs: 1000,
    log: (m) => logs.push(m),
  });
  const started: Array<{ req: DialRequest; line: Line<FakePhone>; done: () => void }> = [];
  const gate = new DialGate<FakePhone>(
    lines,
    start ?? (async (req, line, done) => { started.push({ req, line, done }); }),
    (m) => logs.push(m),
  );
  return { gate, lines, created, started, logs };
}

test("invalid body -> 400, nothing registered, not busy", async () => {
  const { gate, created } = setup();
  assert.equal(await gate.admit({ call_id: "c1", phone: "nope" }), 400);
  assert.equal(await gate.admit({ ...BODY, sip: { ...SIP, domain: "x:5060" } }), 400);
  assert.equal(created.length, 0);
  assert.equal(gate.busy, false);
});

test("no sip and no default line -> 503 and the gate frees up", async () => {
  const { gate, started } = setup();
  assert.equal(await gate.admit(BODY), 503);
  assert.equal(gate.busy, false);
  assert.equal(await gate.admit(BODY), 503); // not 409
  assert.equal(started.length, 0);
});

test("registration failure -> 502 and the gate frees up", async () => {
  const { gate, started, created } = setup(["fail"]);
  assert.equal(await gate.admit({ ...BODY, sip: SIP }), 502);
  assert.equal(gate.busy, false);
  assert.equal(created[0].revoked, true);
  assert.equal(started.length, 0);
});

test("registers before replying; 409 while registering or in a call; done() frees the gate once", async () => {
  const { gate, created, started, lines } = setup(["deferred"]);
  let status: number | undefined;
  const p = gate.admit({ ...BODY, sip: SIP }).then((s) => { status = s; });
  await sleep(5);
  assert.equal(status, undefined); // still registering: no reply yet
  assert.equal(await gate.admit({ ...BODY, call_id: "c2", sip: SIP }), 409);
  created[0].release!();
  await p;
  assert.equal(status, 202);
  assert.equal(started.length, 1);
  assert.deepEqual(started[0].req, { ...BODY, sip: SIP });
  assert.equal(started[0].line.softphone, created[0]);
  assert.equal(await gate.admit({ ...BODY, call_id: "c3" }), 409); // busy in the call
  started[0].done();
  started[0].done(); // idempotent
  assert.equal(gate.busy, false);
  await sleep(80); // released exactly once -> idle revoke after idleMs
  assert.equal(created[0].revoked, true);
  assert.equal(lines.size, 0);
});

test("start() rejecting frees the gate and releases the line", async () => {
  const { gate, logs } = setup([], async () => { throw new Error("ws down"); });
  assert.equal(await gate.admit({ ...BODY, sip: SIP }), 202);
  await sleep(5);
  assert.equal(gate.busy, false);
  assert.ok(logs.some((l) => l.startsWith("dial failed call_id=c1")));
  for (const l of logs) {
    assert.equal(l.includes(SIP.password), false);
    assert.equal(l.includes(SIP.username), false);
  }
});

test("default line serves a sip-less dial", async () => {
  const { gate, lines, started } = setup();
  await lines.setDefault({ ...SIP, username: "16505550000" });
  assert.equal(await gate.admit(BODY), 202);
  assert.equal(started[0].line.isDefault, true);
});

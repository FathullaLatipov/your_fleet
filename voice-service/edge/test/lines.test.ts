import { test } from "node:test";
import assert from "node:assert/strict";
import { LineCache, LineRegistrationError, NoLineError, lineTag } from "../src/lines.ts";
import type { SipInfo } from "../src/validate.ts";

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

const DEFAULT: SipInfo = {
  domain: "sip.ringcentral.com",
  outboundProxy: "sip10.ringcentral.com:5096",
  username: "16505550000",
  password: "default-SECRET-pw",
  authorizationId: "800000000",
};
const USER: SipInfo = {
  domain: "sip.ringcentral.com",
  outboundProxy: "sip20.ringcentral.com:5096",
  username: "16505550123",
  password: "user-SECRET-pw",
  authorizationId: "802398123",
};
const SECRETS = [DEFAULT.password, USER.password, DEFAULT.username, USER.username, "sip10.ringcentral", "sip20.ringcentral"];

type Behavior = "ok" | "fail" | "hang" | "sip403";
class FakePhone {
  registered = false;
  revoked = false;
  constructor(public sip: SipInfo, private behavior: Behavior) {}
  async register() {
    if (this.behavior === "hang") return new Promise<void>(() => {});
    if (this.behavior === "fail") throw new Error(`connect failed to ${this.sip.outboundProxy} as ${this.sip.username}:${this.sip.password}`);
    if (this.behavior === "sip403") throw new Error("Failed to register: SIP/2.0 403 Forbidden");
    this.registered = true;
  }
  revoke() { this.revoked = true; }
}

function setup(behaviors: Behavior[] = [], opts: { idleMs?: number; registerTimeoutMs?: number } = {}) {
  const created: FakePhone[] = [];
  const logs: string[] = [];
  const cache = new LineCache<FakePhone>({
    create: (sip) => {
      const p = new FakePhone(sip, behaviors[created.length] ?? "ok");
      created.push(p);
      return p;
    },
    idleMs: opts.idleMs ?? 40,
    registerTimeoutMs: opts.registerTimeoutMs ?? 40,
    log: (m) => logs.push(m),
  });
  const noSecretsLogged = () => {
    for (const l of logs) for (const s of SECRETS) assert.equal(l.includes(s), false, `log leaked ${s}: ${l}`);
  };
  return { cache, created, logs, noSecretsLogged };
}

test("lineTag: last 4 of the username only", () => {
  assert.equal(lineTag("16505550123"), "…0123");
  assert.equal(lineTag("12"), "…12");
});

test("no sip and no default line -> NoLineError", async () => {
  const { cache, created } = setup();
  await assert.rejects(cache.acquire(), NoLineError);
  assert.equal(created.length, 0);
});

test("default line: registered at setDefault, logs 'sip registered', used without sip, never idle-revoked", async () => {
  const { cache, created, logs, noSecretsLogged } = setup();
  assert.equal(await cache.setDefault(DEFAULT), true);
  assert.ok(logs.includes("sip registered"));
  const line = await cache.acquire();
  assert.equal(line.isDefault, true);
  assert.equal(line.softphone, created[0]);
  assert.deepEqual(created[0].sip, DEFAULT);
  cache.release(line);
  await sleep(80);
  assert.equal(created[0].revoked, false);
  assert.equal(created.length, 1);
  noSecretsLogged();
});

test("default line registration failure is not fatal and is retried on demand", async () => {
  const { cache, created, logs, noSecretsLogged } = setup(["fail", "fail", "ok"]);
  assert.equal(await cache.setDefault(DEFAULT), false);
  assert.equal(created[0].revoked, true); // half-open transport disposed
  assert.equal(logs.includes("sip registered"), false);
  await assert.rejects(cache.acquire(), LineRegistrationError);
  const line = await cache.acquire();
  assert.equal(line.isDefault, true);
  assert.equal(created.length, 3);
  assert.ok(logs.includes("sip registered"));
  noSecretsLogged();
});

test("sip identical to the default line reuses it (no second registration of the same device)", async () => {
  const { cache, created } = setup();
  await cache.setDefault(DEFAULT);
  const line = await cache.acquire({ ...DEFAULT });
  assert.equal(line.isDefault, true);
  assert.equal(created.length, 1);
});

test("per-call line: registered once, reused while cached, revoked after idle", async () => {
  const { cache, created, logs, noSecretsLogged } = setup([], { idleMs: 40 });
  const a = await cache.acquire(USER);
  assert.equal(a.isDefault, false);
  assert.equal(a.tag, "…0123");
  assert.deepEqual(created[0].sip, USER);
  assert.equal(created[0].registered, true);
  cache.release(a);
  const b = await cache.acquire({ ...USER });
  assert.equal(b.softphone, created[0]);
  assert.equal(created.length, 1);
  cache.release(b);
  await sleep(90);
  assert.equal(created[0].revoked, true);
  assert.equal(cache.size, 0);
  const c = await cache.acquire(USER); // fresh registration after the idle revoke
  assert.equal(created.length, 2);
  assert.equal(c.softphone, created[1]);
  assert.ok(logs.some((l) => l.includes("…0123")));
  noSecretsLogged();
});

test("a line in use is never idle-revoked; re-acquire cancels a pending revoke", async () => {
  const { cache, created } = setup([], { idleMs: 40 });
  const a = await cache.acquire(USER);
  await sleep(80); // in use: no timer running
  assert.equal(created[0].revoked, false);
  cache.release(a);
  await sleep(10);
  const b = await cache.acquire(USER); // within the idle window
  await sleep(80);
  assert.equal(created[0].revoked, false);
  cache.release(b);
  await sleep(80);
  assert.equal(created[0].revoked, true);
});

test("per-call registration failure -> LineRegistrationError with a safe message, nothing cached", async () => {
  const { cache, created, noSecretsLogged } = setup(["fail", "sip403"]);
  const err = await cache.acquire(USER).catch((e) => e);
  assert.ok(err instanceof LineRegistrationError);
  for (const s of SECRETS) assert.equal(String(err.message).includes(s), false);
  assert.equal(created[0].revoked, true);
  assert.equal(cache.size, 0);
  const err2 = await cache.acquire(USER).catch((e) => e);
  assert.ok(err2 instanceof LineRegistrationError);
  assert.equal(err2.message, "sip 403");
  noSecretsLogged();
});

test("registration that never answers times out and is revoked", async () => {
  const { cache, created } = setup(["hang"], { registerTimeoutMs: 30 });
  const err = await cache.acquire(USER).catch((e) => e);
  assert.ok(err instanceof LineRegistrationError);
  assert.equal(err.message, "timeout");
  assert.equal(created[0].revoked, true);
  assert.equal(cache.size, 0);
});

test("changed credentials for the same user@domain replace the idle cached line", async () => {
  const { cache, created } = setup();
  const a = await cache.acquire(USER);
  cache.release(a);
  const b = await cache.acquire({ ...USER, password: "rotated-SECRET-pw" });
  assert.equal(created[0].revoked, true);
  assert.equal(b.softphone, created[1]);
  assert.equal(created[1].sip.password, "rotated-SECRET-pw");
  assert.equal(cache.size, 1);
});

test("revokeAll revokes the default and every per-call line", async () => {
  const { cache, created } = setup();
  await cache.setDefault(DEFAULT);
  const a = await cache.acquire(USER);
  await cache.acquire({ ...USER, username: "16505559999" });
  cache.release(a);
  cache.revokeAll();
  assert.deepEqual(created.map((p) => p.revoked), [true, true, true]);
  assert.equal(cache.size, 0);
  cache.revokeAll(); // idempotent
});

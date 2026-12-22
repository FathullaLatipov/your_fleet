import { test } from "node:test";
import assert from "node:assert/strict";
import { authorizeDial, validateDialBody } from "../src/validate.ts";

test("authorizeDial", () => {
  assert.equal(authorizeDial("Bearer s3cret", "s3cret"), true);
  assert.equal(authorizeDial(undefined, "s3cret"), false);
  assert.equal(authorizeDial("", "s3cret"), false);
  assert.equal(authorizeDial("Bearer wrong!", "s3cret"), false);
  assert.equal(authorizeDial("Bearer ", "s3cret"), false);
  assert.equal(authorizeDial("s3cret", "s3cret"), false);
  assert.equal(authorizeDial("Bearer ", ""), false);
  assert.equal(authorizeDial("Bearer x", undefined), false);
});

test("validateDialBody", () => {
  assert.deepEqual(validateDialBody({ call_id: "a-b_1", phone: "+15551234567" }), { call_id: "a-b_1", phone: "+15551234567" });
  for (const phone of ["15551234567", "+0551234567", "+1555", "+15551234567\r\n", "+1555123;4567", "+1555<123456", "+1555123456789012345", 5]) {
    assert.equal(validateDialBody({ call_id: "ok", phone }), null, String(phone));
  }
  for (const call_id of ["", "a b", "x".repeat(65), "a;b", 3]) {
    assert.equal(validateDialBody({ call_id, phone: "+15551234567" }), null, String(call_id));
  }
  assert.equal(validateDialBody(null), null);
});

const SIP = {
  domain: "sip.ringcentral.com",
  outboundProxy: "sip10.ringcentral.com:5096",
  username: "16505550123",
  password: "pw-SECRET-9f8e7d",
  authorizationId: "802398123",
};
const BASE = { call_id: "c1", phone: "+15551234567" };

test("validateDialBody: sip absent -> no sip key", () => {
  const v = validateDialBody(BASE);
  assert.deepEqual(v, BASE);
  assert.equal(v && "sip" in v, false);
});

test("validateDialBody: valid sip passes through, extra keys dropped", () => {
  assert.deepEqual(validateDialBody({ ...BASE, sip: SIP }), { ...BASE, sip: SIP });
  const v = validateDialBody({ ...BASE, sip: { ...SIP, codec: "OPUS/16000", ignoreTlsCertErrors: true } });
  assert.deepEqual(v, { ...BASE, sip: SIP });
  // allowed username / authorizationId alphabet: A-Z a-z 0-9 + * # . _ -
  const odd = { ...SIP, username: "a+b*c#d.e_f-9", authorizationId: "Z.9_-" };
  assert.deepEqual(validateDialBody({ ...BASE, sip: odd }), { ...BASE, sip: odd });
  // password: any string 1..256
  const pw = { ...SIP, password: "p ä:@/\"'\\".padEnd(256, "x") };
  assert.deepEqual(validateDialBody({ ...BASE, sip: pw }), { ...BASE, sip: pw });
});

test("validateDialBody: invalid sip -> null", () => {
  const bad: Array<[string, unknown]> = [
    ["null sip", null],
    ["string sip", "sip"],
    ["array sip", [SIP]],
    ["domain with port", { ...SIP, domain: "sip.ringcentral.com:5060" }],
    ["empty domain", { ...SIP, domain: "" }],
    ["domain slash", { ...SIP, domain: "sip.ringcentral.com/x" }],
    ["domain newline", { ...SIP, domain: "sip.ringcentral.com\n" }],
    ["domain too long", { ...SIP, domain: "a".repeat(254) }],
    ["proxy without port", { ...SIP, outboundProxy: "sip10.ringcentral.com" }],
    ["proxy 1-digit port", { ...SIP, outboundProxy: "sip10.ringcentral.com:5" }],
    ["proxy 6-digit port", { ...SIP, outboundProxy: "sip10.ringcentral.com:509600" }],
    ["proxy scheme", { ...SIP, outboundProxy: "tls://sip10.ringcentral.com:5096" }],
    ["proxy userinfo", { ...SIP, outboundProxy: "u@sip10.ringcentral.com:5096" }],
    ["username space", { ...SIP, username: "1650 555" }],
    ["username empty", { ...SIP, username: "" }],
    ["username too long", { ...SIP, username: "1".repeat(65) }],
    ["username CRLF", { ...SIP, username: "1650\r\nX: y" }],
    ["username angle", { ...SIP, username: "1650<sip:x>" }],
    ["authorizationId semicolon", { ...SIP, authorizationId: "8023;x" }],
    ["authorizationId number", { ...SIP, authorizationId: 802398123 }],
    ["password empty", { ...SIP, password: "" }],
    ["password too long", { ...SIP, password: "x".repeat(257) }],
    ["password number", { ...SIP, password: 1234 }],
    ["missing password", { ...SIP, password: undefined }],
  ];
  for (const [name, sip] of bad) {
    assert.equal(validateDialBody({ ...BASE, sip }), null, name);
  }
  // still validates call_id / phone when sip is fine
  assert.equal(validateDialBody({ call_id: "a b", phone: "+15551234567", sip: SIP }), null);
});

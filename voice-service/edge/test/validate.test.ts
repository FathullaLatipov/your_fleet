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

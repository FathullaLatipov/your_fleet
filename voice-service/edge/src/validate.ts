// Pure, SDK-free request validation for POST /dial.
import { timingSafeEqual } from "node:crypto";

const PHONE_RE = /^\+[1-9]\d{6,14}$/;
const CALL_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;

export function authorizeDial(authHeader: string | undefined, token: string | undefined): boolean {
  if (!token || !authHeader) return false;
  const m = /^Bearer (.+)$/.exec(authHeader);
  if (!m) return false;
  const a = Buffer.from(m[1]);
  const b = Buffer.from(token);
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

export function validateDialBody(body: unknown): { call_id: string; phone: string } | null {
  if (!body || typeof body !== "object") return null;
  const { call_id, phone } = body as Record<string, unknown>;
  if (typeof call_id !== "string" || !CALL_ID_RE.test(call_id)) return null;
  if (typeof phone !== "string" || !PHONE_RE.test(phone)) return null;
  return { call_id, phone };
}

// Pure, SDK-free request validation for POST /dial.
import { timingSafeEqual } from "node:crypto";

const PHONE_RE = /^\+[1-9]\d{6,14}$/;
const CALL_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
// A carrier's own RingCentral SIP line (camelCase = ringcentral-softphone option names).
const SIP_DOMAIN_RE = /^[A-Za-z0-9.-]{1,253}$/; // no port
const SIP_PROXY_RE = /^[A-Za-z0-9.-]{1,253}:\d{2,5}$/; // host:port
const SIP_ID_RE = /^[A-Za-z0-9+*#._-]{1,64}$/; // username, authorizationId

/** Secret: never log any field (identify a line by lineTag(username) only). */
export type SipInfo = {
  domain: string;
  outboundProxy: string;
  username: string;
  password: string;
  authorizationId: string;
};

export type DialRequest = { call_id: string; phone: string; sip?: SipInfo };

export function authorizeDial(authHeader: string | undefined, token: string | undefined): boolean {
  if (!token || !authHeader) return false;
  const m = /^Bearer (.+)$/.exec(authHeader);
  if (!m) return false;
  const a = Buffer.from(m[1]);
  const b = Buffer.from(token);
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

/** A well-formed SipInfo with only the five known keys, or null. */
export function validateSip(sip: unknown): SipInfo | null {
  if (!sip || typeof sip !== "object" || Array.isArray(sip)) return null;
  const { domain, outboundProxy, username, password, authorizationId } = sip as Record<string, unknown>;
  if (typeof domain !== "string" || !SIP_DOMAIN_RE.test(domain)) return null;
  if (typeof outboundProxy !== "string" || !SIP_PROXY_RE.test(outboundProxy)) return null;
  if (typeof username !== "string" || !SIP_ID_RE.test(username)) return null;
  if (typeof authorizationId !== "string" || !SIP_ID_RE.test(authorizationId)) return null;
  if (typeof password !== "string" || password.length < 1 || password.length > 256) return null;
  return { domain, outboundProxy, username, password, authorizationId };
}

/** `sip` is optional; when the key is present it must be valid (null is not "absent"). */
export function validateDialBody(body: unknown): DialRequest | null {
  if (!body || typeof body !== "object") return null;
  const b = body as Record<string, unknown>;
  const { call_id, phone } = b;
  if (typeof call_id !== "string" || !CALL_ID_RE.test(call_id)) return null;
  if (typeof phone !== "string" || !PHONE_RE.test(phone)) return null;
  if (!("sip" in b) || b.sip === undefined) return { call_id, phone };
  const sip = validateSip(b.sip);
  if (!sip) return null;
  return { call_id, phone, sip };
}

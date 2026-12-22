// SIP line cache: the env "default line" plus per-call lines from a carrier's own
// RingCentral (POST /dial `sip`). SDK-free: the softphone factory is injected.
//
// Secrets: SipInfo is never logged or put in an error message. A line is identified only
// by lineTag(username) (last 4 chars).
//
// Callers serialize acquire()/release() (the edge's one-call-at-a-time busy gate), so there
// is no in-flight registration dedupe here.
import type { SipInfo } from "./validate.ts";

export interface SoftphoneLike {
  register(): Promise<void>;
  revoke(): void;
}

export interface Line<S> {
  readonly softphone: S;
  readonly isDefault: boolean;
  readonly tag: string;
}

/** No sip in the request and no default line configured (-> 503). */
export class NoLineError extends Error {
  override name = "NoLineError";
}

/** The line could not be registered (-> 502). `message` is a safe reason only. */
export class LineRegistrationError extends Error {
  override name = "LineRegistrationError";
}

class RegisterTimeout extends Error {
  override name = "RegisterTimeout";
}

export const IDLE_REVOKE_MS = 10 * 60 * 1000;
// Under the voice-service's 15 s HTTP read timeout, so the edge answers 502 first.
export const REGISTER_TIMEOUT_MS = 12 * 1000;

export const lineTag = (username: string) => `…${username.slice(-4)}`;

/** A short, secret-free reason: SDK error messages can carry hostnames or credentials. */
export function describeRegisterError(e: unknown): string {
  if (e instanceof RegisterTimeout) return "timeout";
  const msg = e instanceof Error ? e.message : "";
  const m = /^Failed to register: SIP\/2\.0 (\d{3})\b/.exec(msg);
  if (m) return `sip ${m[1]}`;
  return e instanceof Error ? e.name : "unknown";
}

const sameSip = (a: SipInfo, b: SipInfo) =>
  a.domain === b.domain &&
  a.outboundProxy === b.outboundProxy &&
  a.username === b.username &&
  a.password === b.password &&
  a.authorizationId === b.authorizationId;

interface Entry<S> extends Line<S> {
  readonly key: string;
  readonly sip: SipInfo;
  users: number;
  idle?: ReturnType<typeof setTimeout>;
}

export interface LineCacheOptions<S> {
  create: (sip: SipInfo) => S;
  idleMs?: number;
  registerTimeoutMs?: number;
  log?: (msg: string) => void;
}

export class LineCache<S extends SoftphoneLike> {
  private readonly create: (sip: SipInfo) => S;
  private readonly idleMs: number;
  private readonly registerTimeoutMs: number;
  private readonly log: (msg: string) => void;
  private readonly lines = new Map<string, Entry<S>>(); // "username@domain" -> per-call line
  private defaultSip?: SipInfo;
  private defaultLine?: Entry<S>;

  constructor(opts: LineCacheOptions<S>) {
    this.create = opts.create;
    this.idleMs = opts.idleMs ?? IDLE_REVOKE_MS;
    this.registerTimeoutMs = opts.registerTimeoutMs ?? REGISTER_TIMEOUT_MS;
    this.log = opts.log ?? (() => {});
  }

  /** Number of cached per-call lines (the default line is not counted). */
  get size(): number {
    return this.lines.size;
  }

  /** Configure the env default line and try to register it now. A failure is logged and
   *  returns false (not fatal): a later sip-less dial retries the registration. */
  async setDefault(sip: SipInfo): Promise<boolean> {
    this.defaultSip = sip;
    try {
      await this.ensureDefault();
      return true;
    } catch {
      return false;
    }
  }

  /** The line for this call, registered (awaited) if needed. Throws NoLineError or
   *  LineRegistrationError. Pair every successful acquire with one release(). */
  async acquire(sip?: SipInfo): Promise<Line<S>> {
    if (!sip || (this.defaultSip && sameSip(sip, this.defaultSip))) {
      const line = await this.ensureDefault();
      line.users++;
      return line;
    }
    const key = `${sip.username}@${sip.domain}`;
    let entry = this.lines.get(key);
    if (entry && !sameSip(entry.sip, sip)) {
      // Same device, new credentials (the carrier reconnected): replace the stale line.
      if (entry.users > 0) throw new LineRegistrationError("line in use");
      this.drop(entry);
      entry = undefined;
    }
    if (!entry) {
      const tag = lineTag(sip.username);
      let softphone: S;
      try {
        softphone = await this.register(sip);
      } catch (e) {
        this.log(`sip line registration failed user=${tag} reason=${(e as Error).message}`);
        throw e;
      }
      entry = { key, sip, softphone, isDefault: false, tag, users: 0 };
      this.lines.set(key, entry);
      this.log(`sip line registered user=${tag}`);
    }
    clearTimeout(entry.idle);
    entry.idle = undefined;
    entry.users++;
    return entry;
  }

  /** The call on this line ended. A per-call line is revoked after idleMs unused. */
  release(line: Line<S>): void {
    const entry = line as Entry<S>;
    if (entry.users > 0) entry.users--;
    if (entry.isDefault || entry.users > 0 || this.lines.get(entry.key) !== entry) return;
    clearTimeout(entry.idle);
    entry.idle = setTimeout(() => {
      if (entry.users === 0 && this.lines.get(entry.key) === entry) {
        this.drop(entry);
        this.log(`sip line revoked (idle) user=${entry.tag}`);
      }
    }, this.idleMs);
    entry.idle.unref?.();
  }

  /** Revoke every line (shutdown). */
  revokeAll(): void {
    for (const entry of [...this.lines.values()]) this.drop(entry);
    if (this.defaultLine) {
      safeRevoke(this.defaultLine.softphone);
      this.defaultLine = undefined;
    }
  }

  private async ensureDefault(): Promise<Entry<S>> {
    if (this.defaultLine) return this.defaultLine;
    const sip = this.defaultSip;
    if (!sip) throw new NoLineError("no default line");
    const tag = lineTag(sip.username);
    let softphone: S;
    try {
      softphone = await this.register(sip);
    } catch (e) {
      this.log(`default sip line registration failed user=${tag} reason=${(e as Error).message}`);
      throw e;
    }
    this.defaultLine = { key: "", sip, softphone, isDefault: true, tag, users: 0 };
    this.log("sip registered");
    return this.defaultLine;
  }

  /** Create + register within registerTimeoutMs; on any failure revoke the half-open
   *  softphone and throw LineRegistrationError with a secret-free reason. */
  private async register(sip: SipInfo): Promise<S> {
    let softphone: S | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      softphone = this.create(sip);
      const registering = softphone.register();
      registering.catch(() => {}); // a late rejection after a timeout must not go unhandled
      await Promise.race([
        registering,
        new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new RegisterTimeout()), this.registerTimeoutMs);
        }),
      ]);
      return softphone;
    } catch (e) {
      if (softphone) safeRevoke(softphone);
      throw new LineRegistrationError(describeRegisterError(e));
    } finally {
      clearTimeout(timer);
    }
  }

  private drop(entry: Entry<S>): void {
    clearTimeout(entry.idle);
    entry.idle = undefined;
    if (this.lines.get(entry.key) === entry) this.lines.delete(entry.key);
    safeRevoke(entry.softphone);
  }
}

function safeRevoke(softphone: SoftphoneLike): void {
  try {
    softphone.revoke();
  } catch {
    // best effort
  }
}

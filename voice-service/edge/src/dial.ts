// POST /dial admission, SDK-free: validate -> busy -> resolve the line (registered before
// replying) -> start the call. One call at a time across all lines.
import { LineCache, NoLineError, type Line, type SoftphoneLike } from "./lines.ts";
import { validateDialBody, type DialRequest } from "./validate.ts";

export type DialStatus = 202 | 400 | 409 | 502 | 503;

/** Places the call on `line`; must call done() exactly when the call is over (it is
 *  idempotent). A rejection also counts as over. */
export type StartCall<S> = (req: DialRequest, line: Line<S>, done: () => void) => Promise<void>;

export class DialGate<S extends SoftphoneLike> {
  busy = false;

  constructor(
    private readonly lines: LineCache<S>,
    private readonly start: StartCall<S>,
    private readonly log: (msg: string) => void = () => {},
  ) {}

  async admit(body: unknown): Promise<DialStatus> {
    const req = validateDialBody(body);
    if (!req) return 400;
    if (this.busy) return 409;
    this.busy = true; // held while registering, so a concurrent dial gets 409
    let line: Line<S>;
    try {
      line = await this.lines.acquire(req.sip);
    } catch (e) {
      this.busy = false;
      if (e instanceof NoLineError) {
        this.log(`dial refused call_id=${req.call_id}: no sip line`);
        return 503;
      }
      this.log(`dial refused call_id=${req.call_id}: sip line registration failed`);
      return 502;
    }
    let over = false;
    const done = () => {
      if (over) return;
      over = true;
      this.busy = false;
      this.lines.release(line);
    };
    this.log(`dial call_id=${req.call_id} line=${line.isDefault ? "default" : line.tag}`);
    this.start(req, line, done).catch((e) => {
      done();
      this.log(`dial failed call_id=${req.call_id}: ${e?.name ?? "Error"}`);
    });
    return 202;
  }
}

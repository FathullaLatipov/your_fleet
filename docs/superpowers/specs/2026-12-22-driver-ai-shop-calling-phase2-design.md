# Driver AI shop-calling — Phase 2: real voice calls (RingCentral + ElevenLabs) — design

> **Written for:** the engineer implementing Phase 2 in YourFleet. Builds directly
> on Phase 1 (`2026-12-21-driver-ai-shop-calling-design.md`), which shipped the
> data model, discovery, ranking, orchestrator, both surfaces, and a deterministic
> **MockEngine**. Phase 2 replaces the mock with **real phone calls**: our AI
> actually dials repair shops, talks (ElevenLabs voice), and collects a
> **fully itemized** quote.

## Intent & why

A driver breaks down and needs a repair fast. Today (Phase 1) the shortlist is
mock-generated. Phase 2 makes it real: the system phones nearby shops, a natural
AI voice asks for **a detailed quote** — the part price, shipping/delivery cost
and time, labor, diagnostic fee, tax, the total, whether the part is in stock,
and the earliest they can do the work — and the driver picks from a ranked
shortlist built from real quotes.

## Goals

- Place **real outbound calls** to US repair shops via **RingCentral Cloud Phone
  SDK** (Node), with a natural **ElevenLabs** voice, in **English**.
- A real-time loop: **STT → Claude (tool-calling) → ElevenLabs TTS**, with
  barge-in (the shop can interrupt), voicemail/no-answer handling, and hard time
  limits.
- Collect a **fully itemized quote** via a Claude tool (`record_quote`), not
  free-text parsing: part $, qty, in-stock, delivery $ + ETA, labor $, diagnostic
  fee, tax, total, earliest service date, warranty, notes.
- **Record audio** of each call (owner chose this) with a spoken disclosure that
  the caller is an automated assistant and the call is recorded.
- Feed results into the existing Phase-1 pipeline: `WorkOrderCall` +
  `WorkOrderQuote` (now with a breakdown), ranking, the web `ShopCallPanel` and
  the Telegram shortlist — **unchanged surfaces**, richer data.
- Fully **reversible**: flag-gated (`SHOP_CALL_ENGINE=ringcentral` vs `mock`),
  allowlist-gated, separate container, additive schema.

## Non-goals (this phase)

- Parallel calls. One SIP device → **one call at a time** (global-sequential),
  same as Phase 1's intent.
- Negotiation / booking over the phone. The AI asks for a quote only; the driver
  books in-app. (A later phase may confirm the booking by call.)
- Languages other than English. (Spanish is a later option.)
- Replacing the mock. Mock stays the default engine and the test backbone.

## Anti-goals

- Never auto-dial real businesses while the engine is being tuned — **test number
  first** (owner chose this), behind an allowlist.
- Never place a call without the spoken AI + recording disclosure.
- Never block an HTTP request for the duration of a live call (calls take
  minutes) — the real engine is **asynchronous**.

## Constraints

### Legal / compliance (real calls to real businesses)

- **AI disclosure.** Several states (e.g. California's "Bot" law, and a growing
  list) require disclosing that the caller is an automated/AI system. The call
  **opens** with it, always.
- **Recording consent.** Many states are **two-party (all-party) consent** for
  recording (CA, FL, WA, IL, PA, …). Announcing "this call is recorded" at the
  start and continuing the conversation is the standard way to obtain consent.
  The opening line states it; if the shop objects, the AI stops and ends the call
  politely (configurable). Recording is **on** per the owner's choice, gated by
  the disclosure.
  - **Objection → delete the partial recording (default, owner-overridable).**
    Recording starts at call-open, before the shop's continuation secures consent.
    If the shop objects before consenting, the captured segment is the legal
    exposure the disclosure exists to avoid, so the voice-service's finalize step
    **deletes the partial audio and uploads no `recording_path`** (outcome
    `declined`). The text transcript/outcome may still post. An owner who wants to
    retain can flip a flag — but the safe default is delete.
- **Calling hours / TCPA.** Business-to-business calls to published shop numbers,
  initiated per a driver's request, during business hours. Keep a per-call
  **allowlist** and sane hours; no auto-retry storms.
- **DNC.** Honor a do-not-call flag on a business; never dial a flagged number.
- This design encodes the mechanisms (disclosure line, allowlist, hours, DNC);
  the **owner/legal sign-off** gates turning on real shops (Rollout 2b).

### Reversibility (first-class, carried from Phase 1)

- `SHOP_CALL_ENGINE=ringcentral` switches the real engine on; `mock` (default)
  keeps Phase 1 behavior. `SHOP_CALL_ENABLED=false` still hides the whole feature.
- The Node **voice-service is a separate container** (its own image/compose
  service) — stop it and the feature degrades to "no calls," nothing else breaks.
- **Allowlist** (`SHOP_CALL_ALLOWLIST`): while set, only those numbers are
  dialable (test number in 2a). Empty = allowlist disabled (2c, after sign-off).
- Schema changes are **additive & nullable** (one JSON column + a few call
  columns), with a reversible migration (`downgrade` drops them).

### Secrets

- **SIP credentials** (5 values) and provider keys live only in server env, never
  printed/logged/committed; each new name goes in `.env.example`. Phone numbers,
  transcripts and recordings are personal data — IDs only in logs.

## Approaches considered

**Telephony — RingCentral Cloud Phone SDK (chosen).** The owner already runs
RingCentral and chose it. The SDK (`ringcentral-softphone-ts`, Node) registers as
a **SIP device** and exposes raw audio: `on("audio")` (inbound) and
`streamAudio()` (outbound), default codec **`OPUS/16000` = 16-bit PCM, 16 kHz,
mono** — exactly what Deepgram STT and ElevenLabs (`pcm_16000`) use, so **no
resampling**. Alternative (Twilio Media Streams, reusing `call-agent`'s pipeline)
was rejected to stay single-vendor. Cost: the SDK needs SIP-device provisioning
and is Node-only (hence a Node service).

**The "brain" — custom STT→Claude(tools)→TTS loop (chosen),** mirroring the
proven `call-agent` mechanics (barge-in, structured outcome via a tool), but
**rewritten in Node** (RingCentral SDK is Node; `call-agent` is Python/Twilio and
a different domain). Alternative (ElevenLabs Conversational-AI "Agents", which
bundles STT+LLM+TTS+turn-taking) was rejected because it wants to own the audio
transport and doesn't cleanly consume RingCentral's raw PCM; a custom loop gives
full control over the itemized-quote tool flow.

**STT — Deepgram streaming (chosen)** (`linear16`, 16 kHz, low latency, phone-
tuned, word timestamps + endpointing for turn-taking). `call-agent` used Azure;
Deepgram's Node streaming SDK is the cleaner fit. Azure is a documented fallback.

## Architecture

Two processes, clear split:

```
┌──────────────────────────── YourFleet Python backend (existing) ────────────────────────────┐
│  orchestrator.run_quote_calls (engine=ringcentral → ASYNC path):                              │
│    • discovery (Phase 1) → candidate shops                                                     │
│    • per shop: create WorkOrderCall(QUEUED), POST a job to the voice-service                   │
│    • returns immediately (status stays looking_for_shop)                                       │
│  internal callback API: POST /api/internal/shop-calls/{call_id}/result  (bearer-token auth)   │
│    • settles ONE WorkOrderCall row (transcript, recording, costs); if quoted → WorkOrderQuote  │
│    • re-ranks all quotes so far; first quote → quote_received → notify; progressive updates     │
│    • when the last non-terminal row settles → empty-path fallback (radius expand / manual list) │
└───────────────────────────────────────────────────────────────────────────────────────────────┘
                 │  POST /calls {call_id, phone, context, callback_url}        ▲ POST result + recording
                 ▼                                                              │
┌──────────────────────── Node voice-service (NEW, separate container) ────────────────────────┐
│  job queue (single worker — one SIP device, sequential)                                        │
│  per call:  RingCentral Softphone.register() → .call(phone)                                     │
│     real-time loop while connected:                                                             │
│        on("audio") PCM16k → Deepgram stream → partial/final transcript                          │
│        Claude (Messages API, tools) decides reply + fills record_quote                          │
│        ElevenLabs TTS (pcm_16000) → streamAudio(); barge-in → streamer.stop()                   │
│        capture mixed PCM → recording file                                                       │
│     end (disposed / end_call tool / timeout) → extract final quote → POST result               │
└───────────────────────────────────────────────────────────────────────────────────────────────┘
```

Why async: a live call lasts minutes; the Phase-1 inline path (fine for the
instant mock) cannot block an HTTP request that long. The **mock engine keeps the
inline path**; the **ringcentral engine uses the async job+callback path**.

### RingCentral specifics (verified via current SDK docs)

- Auth is **SIP-device credentials** (not the OAuth app's Client ID/secret):
  `SIP_INFO_DOMAIN`, `SIP_INFO_OUTBOUND_PROXY`, `SIP_INFO_USERNAME`,
  `SIP_INFO_PASSWORD`, `SIP_INFO_AUTHORIZATION_ID`. Obtained in
  service.ringcentral.com → Devices & Numbers → an extension's **Existing Phone**
  device → Set Up and Provision → **Set up manually using SIP**. Needs an
  extension with a digital line (owner confirmed available).
- Place a call: `await softphone.register(); const cs = await softphone.call(e164)`;
  events `answered`, `non2xxResponse({statusCode,reasonPhrase})`, `disposed`.
- Audio: `cs.on("audio", (buf) => …)` inbound PCM16k; `cs.streamAudio(buf)`
  outbound, returns a streamer with `stop()/pause()/resume()` and `finished`
  (one streamer at a time → use for barge-in and turn-taking).
- Codec `OPUS/16000` (default). No resampling to Deepgram/ElevenLabs.

### The real-time call loop (the hard core)

1. Register + dial. If `non2xxResponse` or no `answered` within N s → outcome
   `no_answer`/`busy`/`failed`, hang up.
2. **Voicemail/machine detection:** long uninterrupted speech right after answer,
   or beep patterns → classify as machine → leave no quote, outcome `no_answer`
   (do **not** read the script to a machine). Heuristic + Claude confirmation.
3. **Opening line** (TTS): AI + recording disclosure, then the ask. Example:
   *"Hi, this is an automated assistant calling for {carrier} about a truck repair
   quote. This call is recorded. Do you have a minute to give me a price and
   timeline?"*
4. **Turn loop:** Deepgram endpointing marks end-of-utterance → send transcript +
   running state to Claude (Messages API with tools) → Claude either speaks
   (text → ElevenLabs → `streamAudio`) or calls a tool. **Barge-in:** if Deepgram
   emits speech while a streamer is playing, `streamer.stop()` and listen.
5. **Tools Claude can call:**
   - `record_quote(breakdown)` — fill/append the itemized quote (schema below).
     May be called multiple times as info arrives; last state wins.
   - `set_outcome(outcome, note?)` — `quoted` | `no_quote` | `declined` |
     `callback_requested` | `wrong_number`.
   - `end_call(reason)` — wrap up and hang up.
6. **Guards:** max call duration (e.g. 180 s), max silence (e.g. 10 s), max turns;
   on any limit → `set_outcome` best-effort + `end_call`.
7. On `disposed`: finalize recording, compute costs, POST result.

### Itemized quote schema (`record_quote` tool / `WorkOrderQuote.breakdown`)

```jsonc
{
  "parts": [
    { "name": "steer tire 295/75R22.5", "qty": 1,
      "unit_price_cents": 42000, "in_stock": true,
      "delivery_cost_cents": 0, "delivery_eta": "in stock, today" }
  ],
  "labor_cents": 9000,
  "labor_hours": 1.0,
  "diagnostic_fee_cents": 0,
  "shipping_cents": 0,            // order-level shipping if not per-part
  "tax_cents": 3200,
  "subtotal_cents": 51000,
  "total_cents": 54200,          // mirrored into WorkOrderQuote.price_cents for ranking
  "eta_minutes": 90,             // when they can complete the work
  "earliest_service": "today 3pm",
  "warranty": "1 yr / 100k mi",
  "availability_notes": "mobile unit can come to you",
  "currency": "USD"
}
```

- `total_cents` → `WorkOrderQuote.price_cents` (ranking unchanged: price+ETA+dist).
- `eta_minutes` → existing column. The full `breakdown` JSON is stored for display.

### Backend ↔ voice-service contract

- **Dispatch** (backend → node): `POST {VOICE_SERVICE_URL}/calls`
  `{ call_id, phone_e164, context:{carrier_name, service_type, description,
  ai_analysis, questions[]}, callback_url, record:true, lang:"en" }`.
  Auth: bearer `VOICE_SERVICE_TOKEN`. Node enqueues; 202 Accepted.
- **Result** (node → backend): `POST /api/internal/shop-calls/{call_id}/result`
  `{ status, outcome, transcript[], breakdown?, total_cents?, eta_minutes?,
  costs:{llm_usd,tts_chars,stt_usd}, recording_upload }`. Auth: same bearer.
  Backend validates `call_id` → writes `WorkOrderCall` + (if quoted)
  `WorkOrderQuote(+breakdown)`, ranks, transitions, notifies. Idempotent on
  `call_id` (a retried callback must not double-insert).
- **Recording upload:** node PUTs the audio to a backend endpoint (stored on the
  shared media volume, like walk-around videos) → `WorkOrderCall.recording_path`.

### Async lifecycle: completion, idempotency, progressive notify

Phase 1's engine is **inline/synchronous** — one request dials every candidate,
ranks once, notifies once, and runs the "no usable quotes → expand radius / show
manual list" fallback with all results in hand. The real engine can't: quotes
arrive one callback at a time over minutes. These rules reconcile the async path
with that Phase-1 behavior (builder-check findings #1–#3; resolved as builder
calls, owner may override the UX choice).

- **Outstanding-call ledger = the QUEUED rows.** At dispatch the orchestrator
  creates one `WorkOrderCall(QUEUED)` per candidate; that set *is* the batch. A
  callback moves its row to a terminal status (COMPLETED / NO_ANSWER / BUSY /
  FAILED). "Batch done" = no non-terminal row remains for the WO. The last
  callback to settle a row owns the completion step — no separate counter needed.
- **Ranking: per-callback.** Each callback that yields a quote writes the
  `WorkOrderQuote(+breakdown)` and re-runs `rank_quotes` over all quotes so far.
  Ranking is idempotent and cheap; re-running it is the simplest correct choice.
- **Notify: progressive (owner-overridable).** The driver is stranded and wants
  speed, so the shortlist appears as soon as the **first** quote lands
  (LOOKING_FOR_SHOP → QUOTE_RECEIVED) and grows/re-orders as more arrive, rather
  than waiting for all N. Web already polls `listQuotes` — no change. **Telegram:**
  send one "📞 Calling shops…" message, store its `message_id` on the WO, and
  `editMessageText` it into the ranked shortlist on each new quote; a final edit
  when the batch is done. (The alternative — hold until all settle — is a one-line
  switch if the owner prefers a single clean shortlist.)
- **Completion / empty-path fallback.** When the batch is done: if ≥1 quote, final
  notify + stop. If **zero** quotes, run the Phase-1 fallback — expand the search
  radius once and dispatch a *new* batch to businesses not already called; if that
  also yields nothing, present the discovered shops as a manual-call list (the
  existing Phase-1 message).
- **Idempotency — keyed on the batch and the business, not a blanket "any row
  exists" guard.** Phase 1 bails if *any* `WorkOrderCall` exists for the WO; that
  would block both re-taps and the radius-expand re-dispatch. Phase 2:
  - An external re-tap of get-quotes **while a batch is live** (any non-terminal
    row) → no-op with "calls already in progress."
  - The internal radius-expand dispatches only businesses with **no existing
    `WorkOrderCall` row for this WO** (per-(WO, business) dedupe) — never double-
    dials a shop.
  - A **retried result callback** for an already-terminal `call_id` is a no-op
    (no double-insert of a quote).

### Data model changes (additive, reversible)

- `WorkOrderQuote`: add `breakdown JSON NULL` (dict → JSONB auto-map).
- `WorkOrderCall`: add `recording_path String NULL`, `voice String NULL`,
  `language String(8) NULL`, `stt_usd Float NULL`. (`transcript`, `outcome`,
  `llm_usd`, `tts_chars`, `duration_s`, `status` already exist.)
- New `WorkOrderCallStatus` already covers QUEUED/DIALING/ANSWERED/NO_ANSWER/
  BUSY/FAILED/COMPLETED.
- One new migration; `downgrade` drops the added columns.

### Config (new settings → names in `.env.example`)

Backend: `SHOP_CALL_ENGINE=ringcentral` (switch), `VOICE_SERVICE_URL`,
`VOICE_SERVICE_TOKEN` (shared bearer), `SHOP_CALL_ALLOWLIST` (comma E.164; empty =
off), `SHOP_CALL_CALLING_HOURS` (local window), `SHOP_CALL_MAX_CALL_S`.

Voice-service (its own env): `SIP_INFO_DOMAIN/OUTBOUND_PROXY/USERNAME/PASSWORD/
AUTHORIZATION_ID`, `ANTHROPIC_API_KEY`, `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`,
`DEEPGRAM_API_KEY`, `VOICE_SERVICE_TOKEN`, `YOURFLEET_CALLBACK_BASE`, `RECORD=true`.

## Cost controls

- Per answered call ≈ RingCentral PSTN minutes + Deepgram (~$0.0043/min) +
  ElevenLabs credits + Claude tokens ≈ order of **$0.10–0.30**; N≤5 shops ≈ **~$1
  per fully-called work order**. Mock stays free.
- Hard caps: `SHOP_CALL_MAX_SHOPS` (exists), `SHOP_CALL_MAX_CALL_S`, no auto-retry
  loops, sequential only. Allowlist bounds who can be dialed.

## Rollout

- **2a — test number (first).** `SHOP_CALL_ENGINE=ringcentral`,
  `SHOP_CALL_ALLOWLIST=<owner's phone>`. Dial only that number; a human role-plays
  a shop. Validate the full loop: disclosure, STT/turn-taking/barge-in, the
  `record_quote` itemization, recording capture, result callback, shortlist
  render. No real businesses.
- **2b — allowlist of real shops.** After owner/legal sign-off on the disclosure
  + recording posture, add a few real shop numbers to the allowlist; observe
  quality and transcripts.
- **2c — general.** Clear the allowlist (discovery picks numbers), keep hours/DNC/
  caps. Gated on 2b results.

## Rollback

1. **Instant:** `SHOP_CALL_ENGINE=mock` (back to Phase 1) or
   `SHOP_CALL_ENABLED=false` (feature gone) + restart API.
2. **Stop calls only:** stop the voice-service container; backend degrades to "no
   quotes / call these numbers."
3. **Schema:** `alembic downgrade -1` drops the Phase-2 columns.
4. **Code:** the voice-service is a separate image; the backend async path is
   flag-gated and additive.

## Open decisions for the owner (to confirm before/while building)

1. **SIP credentials** — provide the 5 `SIP_INFO_*` values (server `.env` only).
2. **Caller ID / outbound number** — which RingCentral number shops see.
3. **ElevenLabs voice** — pick the English voice id (tone: calm, professional).
4. **Disclosure wording** — approve the exact opening line (legal-sensitive).
5. **Server access** — where the voice-service container runs (same VPS, own
   compose service) and where SIP/provider secrets are stored.

## Build revision (chosen 2026-12-22): reuse `call-agent` + RingCentral, in `yourfleet/voice-service/`

The owner made two build decisions after recon showed that `call-agent/`
(WolfCity-Finance's own, actively-developed Python voice agent, already sitting
in this working tree) implements ~90% of the needed loop. These **supersede the
"Node voice-service from scratch + Deepgram" choice above** while keeping every
Goal, Constraint, legal posture, the backend↔voice-service contract, the
itemized-quote schema, the async lifecycle rules, and the rollout unchanged.

**Decision 1 — reuse `call-agent`'s Python conversation core, swap telephony to
RingCentral.** `call-agent` is Python (Twilio); the RingCentral Cloud Phone SDK
(`ringcentral-softphone-ts`) is **Node/TS only**. Rather than a pure-Python SIP
stack (fragile; no first-party SDK) or REST/RingOut (no raw media), RingCentral
is realized as a **thin Node SIP edge** that bridges media to the reused Python
session over a WebSocket — the same shape `call-agent` already uses for Twilio
Media Streams.

**Decision 2 — vendor into `yourfleet/voice-service/`.** The reusable modules are
copied into a new, self-contained directory in the YourFleet repo (not a
submodule, not a branch of `call-agent`). YourFleet stays self-contained; the
trade-off (a fork of `call-agent` that can drift) is accepted.

### Revised architecture

```
YourFleet backend (Plan A — DONE, engine=ringcentral async path)
   │  POST {VOICE_SERVICE_URL}/calls {call_id, phone_e164, context, callback_url, record, lang}
   ▼
┌─ yourfleet/voice-service/  (Python, vendored call-agent core) ──────────────────────┐
│  intake API (FastAPI) + single-worker job queue (one SIP device → sequential)        │
│  per job: tell the Node edge to dial → the edge connects back to this service's       │
│    /stream WS and bridges media as Twilio-shaped frames → the reused PhoneCall         │
│    session runs: streaming STT (Azure, English) → ClaudeBrain (SHOP tool profile)      │
│    → ElevenLabs TTS (mu-law 8k); barge-in; voicemail guard; hard time caps             │
│  capture inbound+outbound audio → recording file (consent-on-objection delete)         │
│  on end: POST result to callback_url + PUT recording to the backend  (bearer auth)     │
└────────────────────────────────────────────────────────────────────────────────────┘
   ▲ POST /dial {call_id, phone}        │ WS /stream?call_id=  (Twilio-shaped: start/media/mark/clear/stop)
   │                                    ▼
┌─ yourfleet/voice-service/edge/  (Node, ringcentral-softphone-ts) ───────────────────┐
│  Softphone({ ...SIP creds, codec: "PCMU/8000" })  → register() once, one call at a time│
│  /dial → softphone.call(e164); on("audio")(mu-law 8k Buffer) → base64 → Twilio-shaped  │
│    {"event":"media","media":{"payload":…,"track":"inbound"}} over WS                   │
│  WS media in → base64-decode → streamAudio(buf); {"event":"clear"} → streamer.stop()    │
│  streamer "finished" → synthesize a Twilio {"event":"mark"} echo (PhoneCall turn-done)  │
│  non2xxResponse/disposed → {"event":"stop"} + outcome hint                              │
└────────────────────────────────────────────────────────────────────────────────────┘
```

**Why this is low-risk reuse.** RingCentral's `codec:"PCMU/8000"` yields **mu-law
8 kHz** — exactly Twilio's wire format — so `call-agent`'s audio codecs
(`audio.py`) and the whole `PhoneCall` media path are reused unchanged. The one
Twilio-ism that RingCentral lacks is the **`mark`-echo = "caller finished hearing
the clip"** turn-completion signal; the edge **synthesizes it from the SDK
streamer's `finished` event**, so `PhoneCall`'s turn timing works untouched.

### Reuse / replace map (from the call-agent seam analysis)

- **Reuse ~unchanged (vendor-copy):** `brain.py` (ClaudeBrain streaming tool loop,
  SentenceSplitter, Turn/Action, usage costing), `speech/*` streaming adapters
  (`azure_stream`, `elevenlabs_tts`, `phone_voice`, `guard`, `base`, `lang`,
  `pronounce`), `audio.py` (mu-law codecs/resample), `qa.py`, `config.py`
  (trimmed), and `PhoneCall` (`phone_live.py`) + its WS-driver (`platform/voice.py`
  shape) + the streaming-STT factory (`lab_live.default_stt_factory`).
- **Replace / new:** `telephony/twilio.py` → the **Node RingCentral edge** +
  a small Python `/dial` client; the **SHOP tool profile** (`record_quote`,
  `set_outcome`, `end_call`) replacing the sales tools; a **repair-shop English
  system prompt** replacing `prompts.system_prompt`; the **intake `POST /calls`**
  endpoint (matches Plan A's dispatch contract, not call-agent's lead-based one);
  the **result `POST callback_url`** step (modeled on `to_kommo`, slotted into the
  session's finalize/`finally` block) + **recording PUT**; recording capture +
  consent-on-objection delete. CRM/Kommo, lead/board, memory, legacy
  `CallSession`/`app.py` are **not** vendored.
- **Brain refactor (small):** make the tool set + system prompt a per-session
  **profile** injected into `ClaudeBrain.__init__` (today `TOOLS` is a module
  global and the prompt is hard-coded to the sales domain), so the same engine
  serves the shop-quote profile. Keep `ScriptedBrain` for keyless tests.

### STT choice

Reuse `call-agent`'s **Azure streaming STT** for English (already integrated,
word/endpointing-based turn-taking). **Deepgram is deferred** (optional later via
config) — reusing the existing adapter is less new code and keeps the proven
turn-taking. This narrows the Deepgram goal above to "nice-to-have," not required.

### Unchanged from the original design

The **backend↔voice-service contract** (dispatch body, result callback, recording
PUT, idempotency on `call_id`), the **itemized `record_quote` schema →
`WorkOrderQuote.breakdown`**, the **async lifecycle** (outstanding-row ledger,
per-callback ranking, progressive Telegram notify, radius-expand/manual fallback —
all already built on the backend in Plan A), the **legal posture** (AI +
recording disclosure, allowlist, calling hours, DNC, consent-on-objection delete),
**cost caps**, and the **rollout (2a test number first → 2b allowlisted real shops
→ 2c general)** and **rollback** all stand exactly as written above. The owner's
open decisions (SIP creds, caller ID, ElevenLabs English voice id, disclosure
wording, server placement) still gate turning on real calls.

## Out of scope (future)

Parallel calls (multiple SIP devices), phone-based booking/negotiation, Spanish,
sentiment/QA scoring, a dispatcher live-listen console.

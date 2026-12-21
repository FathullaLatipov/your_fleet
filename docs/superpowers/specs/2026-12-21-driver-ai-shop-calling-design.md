# Driver AI shop-calling & quote shortlist — design

> **Written for:** the engineer implementing this feature in YourFleet. Code,
> identifiers and commits in English; the product owner (Wolf) is briefed in
> Russian separately.

## Intent (the why)

A driver whose truck has a problem (blown tire, breakdown, PM, towing, …) should
be able to pick the service and drop their location, and have YourFleet's AI
**call the relevant nearby repair shops itself**, ask each one for a price and an
ETA for *that specific* problem, collect the answers, rank them, and hand the
driver a short list. The driver picks one shop and goes. Today a driver either
calls around themselves or a dispatcher does it by hand; this removes that phone
work and gives an apples-to-apples comparison in minutes.

This is the feature the data model was already shaped for: `WorkOrder.ai_analysis`
carries a comment "Advisory; feeds the future AI call agent", and
`WorkOrder` statuses already include `looking_for_shop → quote_received`, with a
`WorkOrderQuote` table holding `price_cents / eta / note / status(pending→
accepted)`.

## Goals

- Driver, from **Telegram or the web app**, selects a service + location → a work
  order is created (this part largely exists) → one tap starts "get AI quotes".
- The system finds the nearest shops that match the service and have a phone,
  calls up to **N (default 5)**, and asks each for **price + ETA** for the
  described problem.
- Each answer is stored as a `WorkOrderQuote` (price, ETA, notes, which shop),
  with the raw call transcript/outcome kept for audit.
- When calling finishes, the work order moves to `quote_received` and the driver
  gets a **ranked shortlist (top 3–5)** balancing **price + ETA + distance**,
  shown with all three factors so the driver decides.
- Driver accepts one quote → **one driver action commits**: that quote ACCEPTED,
  the others DECLINED, `WorkOrder.business_id/shop_name` set, status → `approved`
  (no separate dispatcher approve step — decided with the owner). A confirmation
  (with the shop's address/phone) is posted back to the driver's Telegram chat and
  the web timeline. The dispatcher sees the result after the fact.
- If the AI reaches no usable quotes (all no-answer/declined, or too few shops even
  at max radius): **first auto-expand the radius and retry**; if still empty, show
  the driver the discovered shops *with phone numbers* to call themselves and
  notify the dispatcher. The work order stays in `looking_for_shop` (not a dead
  end).
- **Build order:** the entire flow ships first against a **mock voice engine**
  (realistic quotes, no real dialing) so it is testable end-to-end immediately;
  the **real RingCentral voice service is a second phase** behind a config flag.

## Non-goals / anti-goals

- Not building a sales CRM / Kanban / lead-nurture system — that is the separate
  `call-agent` product. We borrow its *calling techniques*, not its data model.
- Not consumer outbound marketing. These are B2B calls to repair shops the driver
  asked us to contact.
- v1 does **not** add SMS or email to shops, booking/scheduling with the shop, or
  payment. The driver contacts/visits the chosen shop as today.
- Not replacing the existing human **RingCentral Embeddable click-to-call** — that
  stays for dispatchers. The AI path is a *separate* server-side RingCentral app.
- Not auto-accepting a quote on the driver's behalf. The AI ranks; the human picks.

## Constraints

- **Telephony reality (the key constraint):** the RingCentral integration already
  in the repo is **RingCentral Embeddable** — a browser WebRTC softphone for a
  *human*. It gives no server-side audio, so an AI cannot speak through it. The
  AI path must use the **RingCentral Cloud Phone SDK** (`ringcentral-softphone-ts`),
  a SIP softphone that emits inbound audio as PCM and accepts outbound PCM
  (`streamAudio`) — the supported "AI voice application" path. That SDK is
  **Node/TypeScript**; YourFleet's backend is **Python/FastAPI**. Therefore the
  real calling leg is a **small separate Node voice-service**, mirroring
  call-agent's "voice service as its own process" decision. The Python backend
  never links the SDK; it calls the voice-service over HTTP.
- A **server-side RingCentral app** (VoIP/softphone scope) + an outbound number
  exist and will be supplied via server env (`.env`), never in chat or git.
- Secrets rule (both projects): never print/log/commit keys; never read `.env`
  into chat; new setting → add its *name* to `.env.example`.
- Keys available now: `ANTHROPIC_API_KEY` (Claude) and ElevenLabs. STT for the
  real path can use the **free local whisper** engine (as call-agent does) to
  avoid another paid dependency; Azure STT is an optional upgrade.
- **Concurrency:** one live AI call at a time per account (ElevenLabs/RingCentral
  limits, same as call-agent). The orchestrator calls shops **sequentially**.
- **US calling compliance (gates the real phase, not the mock):** AI disclosure +
  recording notice at call start; honor DNC and "don't call"; calling hours
  08:00–21:00 shop local time; caller ID is a real callback number. Legal review
  required before the first real shop is dialed. The mock phase has none of this
  exposure.
- Production is deployed (VPS backend behind Caddy + Vercel frontend). The real
  voice-service needs its own container on the VPS; the Caddy change is
  append-validate-reload only.

## Approaches considered

**A. Reuse `call-agent` as-is (Twilio) as an external service YourFleet calls.**
Rejected: the owner chose RingCentral; Twilio would add a second telephony vendor
and a second phone number to manage, and call-agent is a different product with
its own auth/DB — we would be gluing two apps, not adding a feature.

**B. Port everything into the Python backend, including a Python SIP softphone
(pjsua2 / aiortc) to talk to RingCentral.** Rejected: RingCentral's supported
real-time-media path is the Node Cloud Phone SDK; a Python SIP/SRTP softphone
against RingCentral is unsupported and fragile, and real-time audio is exactly
where fragility hurts most.

**C. (Chosen) Python backend owns the whole pipeline behind a pluggable
`VoiceEngine`; a `MockEngine` ships first; a small Node voice-service using the
RingCentral Cloud Phone SDK is phase 2.** The Python side does discovery,
queueing, quote storage, ranking and driver notification — all testable now with
the mock. The Node service does exactly one thing: "dial this number, run this
conversation, return `{answered, price_cents, eta_minutes, notes, transcript,
cost}`". Clean separation, matches RingCentral's supported path, and the mock lets
the product owner see the full driver experience before any real call or legal
review.

## What was decided (the how)

### Flow

```
driver (Telegram / web)
  → pick service_type + description + location        [mostly exists today]
  → WorkOrder created with status = OPEN               [exists: create_work_order_row]
  → tap "Get AI quotes"
  → POST /get-quotes: set call_type, transition OPEN → looking_for_shop
       (same transition the existing /send endpoint performs)
  → orchestrator: discover nearest matching shops with phones (geo.py)
  → for each of top-N shops, sequentially: VoiceEngine.call_shop(...)
      → write a WorkOrderCall row (transcript, outcome, cost)
      → write a WorkOrderQuote row via the existing quote path; the first write
        transitions looking_for_shop → quote_received (as add_quote already does)
  → rank quotes (balanced price+eta+distance) → shortlist top 3–5
  → notify driver (Telegram inline buttons + web timeline, poll-based)
  → driver accepts one quote (COMMIT, one action):
      → that quote ACCEPTED, all others DECLINED
      → WorkOrder.business_id/shop_name set
      → transition quote_received → approved
      → confirmation posted to tg_chat_id + web
  → empty/failed: auto-expand radius + retry; if still empty, show discovered
    shops' phone numbers to the driver + notify dispatcher; stay looking_for_shop
```

Note on the existing state machine (`backend/app/api/work_orders.py`): orders are
created **OPEN**; `/send` does OPEN→looking_for_shop; `add_quote` does
looking_for_shop→quote_received; the existing `accept_quote` only *selects* a shop
and stays in quote_received, and a separate `approve` does quote_received→approved
— **both gated by `fleet_user` (dispatcher/owner)**. This feature's driver-facing
"accept" instead **commits** (accept + decline-others + approve in one step), so it
is a *new* driver-authorized action, NOT a reuse of the dispatcher `accept_quote`
endpoint (which keeps its current two-step behavior for the dispatcher UI).

### Shop discovery

- Center on `WorkOrder.location_lat/lng`. These are **best-effort** — the Telegram
  flow only sets them when the location resolves to a point, and a web request may
  have only `location_text`. So `get-quotes` **geocodes `location_text` on demand**
  if lat/lng are null; if there is no location at all, it returns 422 "add a
  location first" rather than calling random shops.
- Reuse `geo.py` radius search. Expand radius in steps (e.g. 50 → 100 → 150 mi)
  until at least N candidates with a usable phone are found, or the max radius is
  hit.
- `service_type → candidate businesses` mapping (builder fills exact predicates):
  tire → category `tire` or amenity `tire_change`/`tire_service`; towing →
  category `towing`; roadside → amenity `roadside`/`roadside_service`; repair/PM/
  inspection → `truck_trailer` / `mobile_mechanic` / repair categories. Always
  require a phone number; prefer higher Google rating as a tiebreak in discovery
  (ranking proper happens after quotes).

### Voice engine (pluggable)

- `app/services/shop_calling/engine.py`: `VoiceEngine` protocol with
  `call_shop(phone, context) -> CallOutcome`. `context` carries service_type, the
  problem description, `ai_analysis` (Gemini's structured read — **may be `None`**;
  it is only set when Gemini is configured and "Analyze" ran, so prompts and
  extraction must work without it), language (uz/en), and the driver's city/state
  for "a truck near X".
- `MockEngine`: returns a realistic `CallOutcome` (answered/no-answer mix,
  plausible price for the service type, ETA, a short note), deterministic under a
  seed for tests. **Phase 1.** Default per-service ranges (owner may tune later —
  these are starting US truck-repair figures, not authoritative): tire (mount a
  road tire) ~$450–750, ETA 30–90 min; roadside ~$150–350 call-out + parts, ETA
  45–120 min; towing ~$500–1,200, ETA 45–90 min; PM ~$250–500, ETA 2–4 h; repair
  ~$300–1,500, ETA 2–8 h; inspection ~$75–150, ETA 1–2 h. ~20% of mock calls
  "no-answer" so the empty/partial paths are exercised.
- `RingCentralEngine`: HTTP client to the Node voice-service
  (`POST /call {phone, context}` → `CallOutcome`). **Phase 2.** Selected by
  `SHOP_CALL_ENGINE=mock|ringcentral` (default `mock`); an allowlist
  (`SHOP_CALL_ALLOWLIST_ONLY` + a test number) mirrors call-agent so the first
  real calls are restricted.

### Node voice-service (phase 2)

- New top-level `voice-service/` (TypeScript). One endpoint: place a RingCentral
  call via `ringcentral-softphone-ts`, run the loop STT (whisper-local/Azure) →
  Claude (streaming, speak each finished sentence) → ElevenLabs
  (`eleven_v4_turbo`), with barge-in, an AI-disclosure + recording opening line,
  a hard max-call-duration, and a `set_call_outcome`-style tool so Claude returns
  `{price_cents, eta_minutes, notes}` structurally. Returns the outcome + cost +
  transcript to the Python backend. Conversation prompts and outcome extraction
  are ported from call-agent's `prompts.py` / `qa.py` patterns.
- Its own container on the VPS (`callshop-voice` or similar), env-supplied
  RingCentral/ElevenLabs/Anthropic creds, not exposed publicly beyond what
  RingCentral SIP needs.

### Ranking

- `ranking.py`: normalize price, ETA (minutes) and distance across the quotes for
  one work order, combine with weights (default **price 0.45 / ETA 0.35 /
  distance 0.20**; builder may tune), lower = better. Quotes with no price or no
  ETA sort below priced+timed ones but are still shown. Return top 3–5. The driver
  sees price, ETA and distance per shop — the score orders, it does not hide.

### Data model additions

- `WorkOrderQuote`: add `eta_minutes: int | None` (numeric ETA for ranking;
  keep the human `eta` string too), `distance_mi: float | None`,
  `work_order_call_id: FK | None`, `rank: int | None`.
- New `WorkOrderCall`: `id, work_order_id, business_id, phone, engine
  (mock|ringcentral), status (queued|dialing|answered|no_answer|busy|failed|
  completed), started_at, ended_at, duration_s, transcript, outcome, llm_usd,
  tts_chars, created_at`. `transcript`/`outcome` use the project's `JSON` column
  type (as `Business.amenities` does — `type_annotation_map` maps `dict` to
  JSON/JSONB; a `list` column needs an explicit `mapped_column(JSON)`), **not**
  raw `jsonb`. Mirrors call-agent's `calls` scoped to a work order; personal data
  (phone) stored but never logged.
- `WorkOrderQuote.shop_name` is NOT NULL (String(255)); the orchestrator always
  populates it from the business name (or a sensible fallback) when writing a
  quote.
- No change to `WorkOrder` statuses — `looking_for_shop` covers "calling",
  `quote_received` covers "shortlist ready".

### Backend services

- `app/services/shop_calling/`: `discovery.py`, `engine.py`, `orchestrator.py`,
  `ranking.py`, `prompts.py`, `extract.py`.
- Orchestration runs in a **DB-queued worker** (`shop-calling-loop` CLI command,
  same shape as the existing `samsara-loop`/`telegram-bot` loops) so sequential
  calling survives API restarts and never double-dials (a per-work-order lock /
  idempotency key). For the mock phase a FastAPI background task is acceptable,
  but the worker is the shipping shape. The queue is **global-sequential** (one
  live call at a time across the whole system); two drivers requesting at once
  serialize — acceptable at current volume, revisit if concurrency is raised.
- API (all new, added alongside the existing dispatcher endpoints, not replacing
  them):
  - `POST /api/work-orders/{id}/get-quotes` — set call_type, transition
    OPEN→looking_for_shop, enqueue the calling job. Requires a resolved location
    (see below). Respects phone/consent/DNC/window in the real phase.
  - `GET /api/work-orders/{id}/quotes` — ranked shortlist with price/ETA/distance
    and call status (reuses the work-order detail shape; driver sees it by polling).
  - `POST /api/work-orders/{id}/driver-accept/{quote_id}` — the **commit** action:
    ACCEPT this quote, DECLINE the others, set business_id/shop_name, transition
    quote_received→approved. Distinct from the dispatcher's `accept_quote`.
  - The Telegram "accept" button triggers the same commit server-side from the bot
    callback (the bot has no JWT; it acts on the work order it created).

### Surfaces

- **Telegram:** extend the existing "Request service" flow — after the work order
  + location, offer "🔎 Find shops (AI call)"; on completion send the ranked
  shortlist as inline buttons (one per shop, showing price · ETA · distance); a
  tap accepts and posts confirmation to `tg_chat_id`.
- **Web:** on the work-order page, a "Get AI quotes" button, a live-ish status
  while calling (poll or existing patterns), and a ranked quotes panel with an
  "Accept" action per shop.

## What is left to the builder

- Exact `service_type → business` SQL predicates in `discovery.py` (the mapping is
  sketched above; the builder writes the precise `SearchFilters`/category/amenity
  predicates), and the radius-expansion steps within `MAX_RADIUS_MILES = 300`.
- Final ranking weights (defaults 0.45/0.35/0.20 above) and exact tie/missing-value
  ordering.
- The Node voice-service internals (phase 2): STT choice default, Claude prompt
  wording per service type (ported from call-agent), ElevenLabs voice per
  language (Rina uz / an English voice), filler/latency tuning.
- Whether the web driver-request form is new or an extension of an existing
  work-order create screen.
- The compliance opening-line wording and the DNC/consent/window checks for the
  real phase (legal review is a human gate before real calls).

### Settled during the builder-check (owner-decided or my call)

- **Driver accept = commit** (accept + decline others + approve, one action) — owner.
- **Empty/failed calls** → expand radius, retry, then show discovered shops' phone
  numbers + notify dispatcher, staying in `looking_for_shop` — owner.
- **Mock price/ETA ranges** per service type — my defaults above, owner tunes later.
- **State machine**: orders start OPEN; `get-quotes` performs OPEN→looking_for_shop;
  quotes land via the existing `add_quote` transition; the driver-commit is a new
  endpoint, the dispatcher's `accept_quote`/`approve` are left unchanged.
- **Null location** → geocode `location_text` on demand, else 422.
- **`ai_analysis` may be None** → prompts/extraction must not depend on it.
- **JSON column type** (not raw jsonb) for `WorkOrderCall.transcript/outcome`.
- **Global-sequential** call queue (one live call at a time).

## Costs (per work order, rough, from call-agent measurements)

- Claude ≈ $0.05 per answered call; ElevenLabs ≈ a few hundred credits per call;
  RingCentral per-minute + number. N≈5 calls, not all answered → order of ~$0.25
  of AI spend per fully-called work order, plus RingCentral minutes. Mock phase
  costs nothing.

## Rollout

1. **Phase 1 (mock):** data model + discovery + MockEngine + orchestrator +
   ranking + Telegram & web surfaces + tests. Ships behind `SHOP_CALL_ENGINE=mock`.
   Deliverable: a driver gets a real, ranked shortlist end-to-end from mock quotes.
2. **Phase 2 (real):** Node voice-service on RingCentral Cloud Phone SDK,
   `RingCentralEngine`, allowlist-first real calls to a test number, compliance
   opening line + checks. Gated on legal review and the RingCentral app creds.
   Deliverable: a real shop quote appears in a work order's shortlist.

## Rollback

The feature is additive and flag-gated, so it reverses cleanly:

1. **Kill switch (set env + restart the API, no code deploy):** set
   `SHOP_CALL_ENABLED=false` (the default) and restart the API process — the
   setting is read through an `lru_cache`d `get_settings()`, so it takes effect
   on restart, not live. All three web endpoints — `POST .../get-quotes`,
   `GET .../quotes`, `POST .../driver-accept/{quote_id}` — 404, the web
   `ShopCallPanel` disappears (the detail page gates the whole block on
   `wo.shop_call_enabled`), and the Telegram "Find shops (AI quotes)" button is
   no longer attached to new requests. Existing work orders and quotes are
   untouched. Verified by `test_get_quotes_disabled_returns_404`.
2. **Full revert (schema):** `cd backend && alembic downgrade -1` drops
   `work_order_calls` and the four additive quote columns
   (`eta_minutes`, `distance_mi`, `work_order_call_id`, `rank`);
   `alembic upgrade head` restores them. Validated up→down→up clean on
   `yourfleet_dev` (head `f6a7b8c9d0e1` ↔ `e5f6a7b8c9d0`). Safe while the flag
   has been off, since no AI calls/quotes rows exist.
3. **Code revert:** the feature is isolated in `app/services/shop_calling/`
   plus flag-gated additions to `work_orders.py` and `telegram.py`; reverting
   the Task 1–8 commits removes it with no change to the pre-existing WO flow.

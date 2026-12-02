# Telegram PTI — rich inspection flow (RaiseDash-style) — Design

Date: 2026-12-02
Status: approved (v1 scope)

## Intent & why
Our driver PTI bot (`@yourfleet1_bot`, mini-app `/tg/pti`) is a bare private-chat
checklist. The reference product (RaiseDash, studied from the demo video
`Get_PTI_from_drivers_in_their_telegram_groups_with_raisedashbot.mp4`) runs the
inspection as a guided, group-friendly flow. The user wants our bot to match that
experience inside our own product/brand ("YourFleet", never "FleetCore").

## Goals (v1)
- `/pti` works **both in a group chat and in a private chat** (hybrid).
- Guided inspection matching the video: **Pre/Post → driver name → Truck & Trailer
  → Share location (one pin) → per-step checklist with an EXAMPLE reference image →
  "Last look" summary → All good / Found a problem → Sent.**
- After submit, the bot **posts a short result back to the originating chat** with a
  link to a read-only report.
- Result still persists as today (PreTripInspection + InspectionDefect rows, Gemini
  review), surfacing in the YourFleet web app.

## Non-goals (later phases)
- **Video walkaround** capture mode (heavy storage/upload). v1 shows Photos; the
  Video card is visible but disabled ("soon") to match the look.
- **Group dashboard** (7-day stats, editable checklist, auto-reminders) and
  **billing / Upgrade**.

## Anti-goals
- No "FleetCore" branding (third-party trademark). Wordmark stays "YourFleet".
- Don't break the existing private WebApp entry while adding the token flow.
- Don't put real customer PII or secrets in logs or external calls.

## Constraints
- Telegram: `web_app` inline buttons don't open reliably for all members in a group.
  → In groups the bot must reply with a **plain URL link** opened in the in-app
  browser (this is what RaiseDash does — browser URL bar visible in the video).
- A browser page opened from a group has **no Telegram `initData`** → needs its own
  auth. → **tokenized link**.
- Bot must see `/pti` in groups → BotFather **group privacy must be disabled**
  (one-time manual step; also accept `/pti@yourfleet1_bot`).

## Approaches considered (entry/auth)
- **A — Tokenized link for both group & private (CHOSEN).** `/pti` creates a
  short-lived signed token bound to (owner, chat_id); bot replies with
  `{frontend}/tg/pti?t=<token>`. `/context` & `/submit` accept the token. Uniform,
  works in groups, matches RaiseDash. Keep the existing initData path working for
  the legacy private WebApp button (backward compatible).
- B — WebApp button in private + URL in group. Two auth paths, more divergence.
  Rejected.
- C — WebApp everywhere. Doesn't work in groups. Rejected.

## The how (decided)

### Bot (`services/telegram.py`)
- `/start <code>` already links by `chat_id` → works in a group too (links the
  group to the carrier). Keep.
- `/pti` (and `/pti@botusername`): look up `TelegramLink` for the chat; if linked,
  create a `PtiToken` and reply with the tokenized link (plain URL + also a WebApp
  button when it's a private chat, for convenience). If not linked, prompt for
  `/start <code>`.
- New `post_result(chat_id, text, url)` to send the completion message back.
- Handle `my_chat_member` / group join: when added to a group, post the intro
  message (like the video). (Optional in v1; include if cheap.)

### Data
- New table **`pti_tokens`**: `token` (unique, random), `owner_user_id`, `chat_id`,
  `driver_name`, `created_at`, `expires_at`, `used_at`. Short TTL (~3h).
- **`PreTripInspection`** new columns: `mode` (`photo`), `trailer_id` (nullable FK),
  `trailer_unit` (str), `lat` (float), `lng` (float), `location_label` (str). Items
  JSON unchanged (already `[{key,label,status,note,photos}]`).
- Alembic migration for both.

### API (`api/tg.py`)
- `_ctx(token_or_initdata)`: resolve carrier/chat from `t=` token first, else fall
  back to initData. Reject expired/used tokens.
- `/context`: accept `t` (or init_data). Return driver_name, **trucks + trailers**,
  and the **rich checklist** (`key, label, desc, example` image URL).
- `/submit`: accept `t` (or init_data) + payload with `mode, driver_name,
  vehicle_id, trailer_id, lat, lng, items, overall` + photos. Persist new fields.
  Mark token used. Best-effort: post result back to `chat_id` with a report link.
- New read-only **report page data**: `/api/tg/report/{id}?k=<sig>` returns the
  inspection for the report page (signed, no auth), OR render a server page. Choose
  a signed JSON + a client page `/tg/report`.

### Checklist content (`telegram.py`)
Replace `PTI_ITEMS` tuples with richer dicts: `key, label, desc, example`. ~10 steps
matching the video's structure (in-cab gauges, front of truck, driver-side tractor,
left door tire, left drive tires, left trailer tires, rear of trailer, right trailer
tires, right drive tires, right side tractor). Keep labels ≤64 chars (defect_type).

### Example images — MY CALL
Bundle clean **SVG reference illustrations** per step in `frontend/public/pti/`
(front, tires, gauges, coupling, lights, mirrors…). No licensing risk, on-brand,
fast. Swappable for real/generated photos later (fal image-gen) — flagged, not in v1.

### Mini-app (`frontend/src/app/tg/pti/page.tsx`)
Keep the `.rd` shadcn skin. New stages:
`loading → setup(mode/name/truck+trailer) → location → checklist(step N of M, with
example image) → summary("Last look") → done`. Reads `?t=` token (falls back to
Telegram initData / `?demo=1`). Geolocation via `navigator.geolocation`. Posts
`t`/init_data + new fields to `/submit`.

### Report page (`frontend/src/app/tg/report/page.tsx`)
Read-only summary a group member can open from the posted link: unit, driver,
type, time, location, per-item status + photos, result. `.rd` skin.

## Security notes
- Token: `secrets.token_urlsafe`, single active, TTL, marked used on submit; bound
  to owner+chat so a token can only write to its own carrier.
- Report link signed (HMAC with server secret) so only the posted URL opens it;
  no enumeration.
- Keep the real-image-only upload validation (no SVG/HTML on disk).

## What's left to the builder
- Exact SVG example artwork (simple, legible, 1 per step).
- Report page layout detail.
- Whether to also send the group "intro" message on join in v1 (include if cheap).

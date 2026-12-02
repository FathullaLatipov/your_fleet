# Telegram PTI Rich Flow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `@yourfleet1_bot`'s PTI flow match the RaiseDash demo video — a guided group/private inspection (mode → name → truck+trailer → location → per-step checklist with example images → "Last look" → result posted back to the chat).

**Architecture:** Hybrid entry via a short-lived tokenized link (`/tg/pti?t=<token>`) that works in both groups and private chats (Telegram web_app buttons don't open in groups). The token authorizes `/context` + `/submit` without Telegram `initData`; the legacy initData path stays working. New inspection fields (mode, trailer, lat/lng) and a signed read-only report page.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, Next.js 16 App Router, React 19, Tailwind v4 (`.rd` shadcn skin), Telegram Bot API (long-poll).

**Spec:** `docs/superpowers/specs/2026-12-02-telegram-pti-rich-flow-design.md`

## Global Constraints
- Brand wordmark is **"YourFleet"**; never "FleetCore" (third-party trademark).
- Keep the existing private WebApp (`initData`) entry working — token auth is additive.
- Uploaded photos must remain real-raster-only (`_image_ext`); never store SVG/HTML/script on disk.
- Checklist `label` ≤ 64 chars (becomes `InspectionDefect.defect_type`).
- `TELEGRAM_BOT_TOKEN` is server-side only; never expose it to the client.
- Token: `secrets.token_urlsafe`, TTL ~3h, marked used on submit, bound to owner+chat.

## Review Focus
- **Expired/used/forged token** at `/context` or `/submit` → reject with 401/403, never resolve to a carrier. (Task 3 tests.)
- **Token's chat belongs to carrier A, payload names a truck of carrier B** → 404, no cross-tenant write. (Task 4 tests, mirrors existing vehicle-owner check.)
- **Location denied / absent** (driver taps "skip" or browser blocks geolocation) → submit still succeeds with null lat/lng. (Task 4 + Task 6.)
- **Group `/pti` with bot privacy ON** → bot never sees the command; documented one-time BotFather step + accept `/pti@username`. (Task 2 tests command parsing.)
- **Post-back send fails** (bot kicked from chat, network) → submit still returns ok; post-back is best-effort/background. (Task 4 tests.)

---

### Task 1: Data model + migration

**Files:**
- Modify: `backend/app/models.py` (add `PtiToken`; add columns to `PreTripInspection`)
- Create: `backend/alembic/versions/<rev>_pti_rich_flow.py`
- Test: `backend/tests/test_pti_tokens.py`

**Interfaces:**
- Produces: `PtiToken(token:str, owner_user_id:UUID, chat_id:int, driver_name:str, expires_at:datetime, used_at:datetime|None)`; `PreTripInspection` new nullable cols `mode:str='photo'`, `trailer_id:UUID|None`, `trailer_unit:str|None`, `lat:float|None`, `lng:float|None`, `location_label:str|None`.

- [ ] **Step 1:** Write failing test `test_pti_token_roundtrip` — create a `PtiToken`, query by `token`, assert owner/chat match and `used_at is None`.
- [ ] **Step 2:** Run it, expect FAIL (model missing).
- [ ] **Step 3:** Add `PtiToken` model + the 6 new `PreTripInspection` columns in `models.py`.
- [ ] **Step 4:** Generate migration: `alembic revision --autogenerate -m "pti rich flow"`; hand-verify it creates `pti_tokens` + adds columns (nullable, defaults). Run `alembic upgrade head` against the test DB.
- [ ] **Step 5:** Run test, expect PASS. Commit.

### Task 2: Rich checklist + example SVG assets + bot command parsing

**Files:**
- Modify: `backend/app/services/telegram.py` (replace `PTI_ITEMS` with rich dicts; `/pti` + `/pti@username` parsing; `make_inspection_link`, `post_result`)
- Create: `frontend/public/pti/*.svg` (one reference illustration per step)
- Test: `backend/tests/test_telegram_pti.py` (extend)

**Interfaces:**
- Produces: `PTI_ITEMS: list[dict]` each `{key, label, desc, example}` (example = `/pti/<key>.svg`); `make_inspection_link(db, link) -> str` (creates a `PtiToken`, returns `{frontend}/tg/pti?t=<token>`); `post_result(client, chat_id, text, url) -> None`.

- [ ] **Step 1:** Write failing tests: `test_pti_command_in_group` (text `/pti@yourfleet1_bot` is recognized) and `test_make_inspection_link_creates_token` (returns URL containing a token that exists in `pti_tokens`).
- [ ] **Step 2:** Run, expect FAIL.
- [ ] **Step 3:** Implement rich `PTI_ITEMS` (~10 steps from the spec), `/pti` handling that strips a trailing `@username`, `make_inspection_link`, `post_result`. `/pti` replies with the link (plus a WebApp button only when `chat.type == "private"`).
- [ ] **Step 4:** Run tests, expect PASS.
- [ ] **Step 5:** Create one legible SVG per step key in `frontend/public/pti/`. Commit.

### Task 3: Token-or-initData auth helper

**Files:**
- Modify: `backend/app/api/tg.py` (`_ctx` resolver)
- Test: `backend/tests/test_tg_webapp.py` (extend)

**Interfaces:**
- Consumes: `PtiToken` (Task 1).
- Produces: `_ctx(db, token: str|None, init_data: str|None) -> (owner_user_id, chat_id, driver_name)`; raises 401 on bad/expired token + bad initData, 403 when neither resolves to a link.

- [ ] **Step 1:** Write failing tests: `test_context_via_token` (valid token → 200 + driver_name/trucks), `test_context_expired_token_401`, `test_context_forged_token_401`.
- [ ] **Step 2:** Run, expect FAIL.
- [ ] **Step 3:** Implement `_ctx`: if `token` present, look up unused non-expired `PtiToken`; else fall back to `validate_init_data` + `TelegramLink`. Wire `/context` to accept `t` form field and return **trailers** too.
- [ ] **Step 4:** Run, expect PASS. Commit.

### Task 4: `/submit` new fields + post-back

**Files:**
- Modify: `backend/app/api/tg.py` (`/submit`)
- Test: `backend/tests/test_tg_webapp.py`

**Interfaces:**
- Consumes: `_ctx` (Task 3), `post_result`/`make_inspection_link` (Task 2), report sig (Task 5).
- Produces: `/submit` persists `mode, driver_name, vehicle_id, trailer_id, lat, lng, location_label`; marks token used; best-effort posts result to `chat_id`.

- [ ] **Step 1:** Write failing tests: `test_submit_via_token_persists_location_and_trailer`, `test_submit_crosstenant_truck_404`, `test_submit_without_location_ok` (null lat/lng), `test_submit_marks_token_used`.
- [ ] **Step 2:** Run, expect FAIL.
- [ ] **Step 3:** Extend `/submit` to accept `t`, parse new payload fields (validate trailer owner like vehicle), persist them, mark token used, and `background.add_task` the post-back (guarded by `TELEGRAM_BOT_TOKEN`). Keep defect-row + Gemini behavior.
- [ ] **Step 4:** Run, expect PASS. Commit.

### Task 5: Signed read-only report endpoint

**Files:**
- Modify: `backend/app/api/tg.py` (`/report/{id}` + `report_sig`)
- Test: `backend/tests/test_tg_webapp.py`

**Interfaces:**
- Produces: `report_sig(id) -> str` (HMAC with `JWT_SECRET`); `GET /api/tg/report/{id}?k=<sig>` → inspection JSON (unit, driver, type, performed_at, location, items w/ photos, result); 403 on bad sig. `make_inspection_link` report variant for the posted URL.

- [ ] **Step 1:** Write failing tests: `test_report_valid_sig_200`, `test_report_bad_sig_403`.
- [ ] **Step 2:** Run, expect FAIL.
- [ ] **Step 3:** Implement `report_sig` + endpoint. Post-back URL from Task 4 uses `{frontend}/tg/report?id=<id>&k=<sig>`.
- [ ] **Step 4:** Run, expect PASS. Commit.

### Task 6: Mini-app rich flow

**Files:**
- Modify: `frontend/src/app/tg/pti/page.tsx`
- Verify: `npx tsc --noEmit`

**Interfaces:**
- Consumes: `/api/tg/context` (token or initData), `/api/tg/submit`.

- [ ] **Step 1:** Read `?t=` token; keep initData + `?demo=1` fallbacks. Fetch `/context` with `t`.
- [ ] **Step 2:** Build stages: `setup` (Photos/Video cards — Video disabled "soon"; name input; Truck + Trailer selects) → `location` ("Share my location" via `navigator.geolocation`, Skip allowed) → `checklist` (Step N of M, example `<img>` from `item.example`, Take photo/Skip, Saved→Next) → `summary` ("Last look": inspection, driver, location, photos count, skipped count + item list) → `done`.
- [ ] **Step 3:** Submit `t`/init_data + `mode, driver_name, vehicle_id, trailer_id, lat, lng, items, overall` + photos.
- [ ] **Step 4:** `npx tsc --noEmit` → EXIT 0. Manual: `/tg/pti?demo=1` walks the whole flow. Commit.

### Task 7: Report page + verification

**Files:**
- Create: `frontend/src/app/tg/report/page.tsx`
- Verify: `npx tsc --noEmit`, backend test suite

**Interfaces:**
- Consumes: `GET /api/tg/report/{id}?k=`.

- [ ] **Step 1:** Report page reads `?id=&k=`, fetches report JSON, renders `.rd` read-only summary (unit, driver, type, time, location, items + photos, result badge).
- [ ] **Step 2:** `npx tsc --noEmit` → EXIT 0; run `pytest backend/tests -q` (all green).
- [ ] **Step 3:** Commit. (Deploy = push `main` → Vercel auto; VPS `docker compose build api && up -d api` + `alembic upgrade head`; note BotFather privacy-off step for groups.)

## Notes for executor
- One-time ops (not code): BotFather → disable group privacy for `@yourfleet1_bot` so it receives `/pti` in groups; run `alembic upgrade head` on the VPS after deploy.
- Example SVGs are my design call (spec): simple, legible, swappable for real/generated photos later.

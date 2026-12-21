# Driver AI shop-calling (Phase 1: mock engine) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A driver requests a service + location (existing work-order flow); the system finds nearby matching shops, "calls" each via a **mock** voice engine to get price + ETA, stores the answers as work-order quotes, ranks them (price+ETA+distance), and shows the driver a shortlist in Telegram and the web app; the driver taps one and it is committed (shop assigned, order approved).

**Architecture:** Additive module `app/services/shop_calling/` (discovery → engine → ranking → orchestrator) driven by new endpoints on the existing work-orders router and by new Telegram callbacks. Quotes land in the existing `WorkOrderQuote` table via the existing status transitions; a new `WorkOrderCall` table records each call. The real RingCentral engine is **Phase 2, a separate plan** — this plan ships only the mock engine behind a feature flag.

**Tech Stack:** FastAPI, SQLAlchemy 2 (`Mapped[...] = mapped_column()`), Alembic (hand-written migrations), Pydantic v2, PostgreSQL cube/earthdistance (via `app/services/geo.py`), Next.js 16 / React 19 / Tailwind (frontend), existing Telegram long-poll bot.

**Spec:** [docs/superpowers/specs/2026-12-21-driver-ai-shop-calling-design.md](../specs/2026-12-21-driver-ai-shop-calling-design.md)

## Global Constraints

- **Reversibility is a first-class requirement (owner asked).**
  - New setting `shop_call_enabled: bool = False` is the **runtime kill switch**: while false, the `get-quotes` / `driver-accept` endpoints return 404, the Telegram "Find shops" button is not shown, and the web button is hidden. Flipping it off instantly disables the feature with no deploy.
  - **Additive only.** Do not modify any existing endpoint or its behavior — the dispatcher's `send`, `add_quote`, `accept_quote`, `approve`, `reject` in `backend/app/api/work_orders.py` stay exactly as they are. New code = new module, new router functions, new columns, new table, new Telegram callbacks.
  - **Migration must be reversible.** `downgrade()` drops the new table and the new columns cleanly; validate up → down → up on the dev DB before committing.
  - **Documented rollback:** (a) set `SHOP_CALL_ENABLED=false` (instant, no deploy); (b) full removal = `alembic downgrade -1` then `git revert <commit>`.
- **Engine default is `mock`.** `shop_call_engine: str = "mock"`. The RingCentral engine is a stub that raises `NotImplementedError` in this phase.
- **Secrets:** never print/log/commit keys; never read `.env`; every new setting's *name* goes in `.env.example`. Personal data (shop phone, transcript) is stored but never written to logs — log IDs only.
- **Enum/column idioms:** `type_annotation_map` maps `dict` → JSON/JSONB automatically; a `list`-typed column needs an explicit `mapped_column(JSON)`. String enums use `str_enum(EnumClass)` (VARCHAR + CHECK). Primary keys use the module `pk()` helper; timestamps use `utcnow`.
- **Work-order router prefix is `/api/fleet/work-orders`** (not `/api/work-orders`).
- **Auth:** `fleet_user = require_roles(UserRole.DRIVER, FLEET_MANAGER, ADMIN)` and `_own_wo(db, user, wo_id)` enforce per-carrier ownership. Reuse both for the web endpoints. The Telegram path has no JWT and acts on the work order tied to the chat (`tg_chat_id`), mirroring the existing bot flow.

## Review Focus

- **Feature flag off must fully hide the feature** — endpoints 404, both UIs hide their triggers. Test the 404 path explicitly (Task 6).
- **Work order with no resolvable location** — `get-quotes` must 422 ("add a location first"), never call random shops (Task 2 + Task 6).
- **No shops found / nobody answers** — orchestrator expands radius, then leaves the order in `looking_for_shop` with the discovered shops' phone numbers surfaced + a dispatcher-notify event, never a dead end or a crash (Task 5).
- **`ai_analysis` is None** — discovery/engine/context must work when Gemini never ran (Task 3/5).
- **Driver-accept is a commit** — accepting one quote DECLINEs the others, assigns the shop, and transitions to `approved` in one action, and must reject a quote that isn't on this work order (Task 6).
- **Concurrency / double-dial** — two `get-quotes` on the same order must not run calls twice; one global sequential pass per order, guarded by an idempotency check (Task 5).

---

## Context: existing code the tasks build on

- `app/services/geo.py`: `@dataclass SearchFilters(lat, lng, radius_miles=50.0, category, biz_type, state, city, min_rating, sort="distance", limit, offset, …)`; `search_businesses(db, f) -> tuple[list[dict], int]` (each row dict has `id, name, category, city, state, phone, lat, lng, rating_avg, google_rating, is_truck_stop, amenities, …`); `resolve_query(db, text) -> {"mode": "point"|"state"|"none", "lat"?, "lng"?}`; `MAX_RADIUS_MILES = 300.0`, `METERS_PER_MILE`.
- `app/api/work_orders.py`: `router = APIRouter(prefix="/api/fleet/work-orders")`; helpers `_own_wo`, `_require_status(wo, *allowed)`, `_event(db, wo, actor, note=, from_status=, to_status=)`, `_transition(db, wo, actor, to, note=)`, `_wo_out(db, wo, detail=False)`, `create_work_order_row(...)`. `fleet_user` imported from `app.api.fleet`.
- `app/models.py`: `WorkOrder` (status default `OPEN`; `location_text/lat/lng`, `ai_analysis: dict|None`, `tg_chat_id`, `business_id`, `shop_name`, `call_type`), `WorkOrderQuote(work_order_id, business_id, shop_name NOT NULL, price_cents, eta:str, note, status)`, `WorkOrderStatus(OPEN, LOOKING_FOR_SHOP, QUOTE_RECEIVED, APPROVED, …)`, `QuoteStatus(PENDING, ACCEPTED, DECLINED)`, `WorkOrderServiceType(REPAIR, PM, INSPECTION, ROADSIDE, TOWING, PARKING, TRUCK_WASH, ORDER_PARTS)`, `BusinessCategory(truck_trailer, pickup_auto, tire, towing, mobile_mechanic, other)`, helpers `pk()`, `utcnow`, `str_enum()`.
- `app/services/telegram.py`: `_finish_request(db, states, key, chat_id, client, st)` creates the WO and posts a summary ending "We're finding a shop…"; `client.send_message(chat_id, html)`, `client.send_inline(chat_id, text, keyboard)`; callback dispatch handles `callback_data` like `req:start`, `req:move:yes`; `notify_tg_shop_assigned(chat_id, wo_number, shop_name, business_id)` exists.
- Tests: `tests/test_api.py` has fixtures `client` (TestClient), `make_business(db, name, lat, lng, **kw)`, `make_user(db, email, role)`; `tests/test_fleet.py`/`test_analytics.py` have `fleet_user(client, db, email=…) -> (user, headers)`; `tests/test_work_orders.py` uses `BASE = "/api/fleet/work-orders"` and creates orders via `client.post(BASE, headers=h, json={...})`. Conftest `db` fixture truncates between tests; `Base.metadata.create_all` means new columns/tables appear automatically.

## File Structure

- Create `backend/app/services/shop_calling/__init__.py`, `discovery.py`, `engine.py`, `ranking.py`, `orchestrator.py`.
- Modify `backend/app/models.py` (new `WorkOrderCall`, new `WorkOrderQuote` columns, new `WorkOrderCallStatus` enum).
- Create `backend/alembic/versions/f6a7b8c9d0e1_shop_calling.py`.
- Modify `backend/app/config.py` (+ `.env.example`).
- Modify `backend/app/api/work_orders.py` (new endpoints + `_wo_out` gains `shop_call_enabled`, quote serialization gains `rank/distance_mi/eta_minutes`).
- Modify `backend/app/services/telegram.py` (button + callbacks + `notify_tg_quotes_ready`).
- Modify `backend/app/schemas.py` if quote/WO response models are typed there (otherwise the endpoints return dicts via `_wo_out`).
- Modify `frontend/src/app/work-orders/[id]/page.tsx` and `frontend/src/lib/api.ts`.
- Tests: `backend/tests/test_shop_calling.py` (new), additions to `tests/test_work_orders.py` and `tests/test_telegram_pti.py`.

---

## Task 1: Data model, config flag, reversible migration

**Files:**
- Modify: `backend/app/models.py` (add `WorkOrderCallStatus`, `WorkOrderCall`; add columns to `WorkOrderQuote`)
- Modify: `backend/app/config.py`, `backend/.env.example`
- Create: `backend/alembic/versions/f6a7b8c9d0e1_shop_calling.py`
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Produces: `WorkOrderCall` ORM model; `WorkOrderQuote.eta_minutes: int|None`, `.distance_mi: float|None`, `.work_order_call_id: uuid|None`, `.rank: int|None`; settings `shop_call_enabled: bool`, `shop_call_engine: str`, `shop_call_max_shops: int`.

- [ ] **Step 1: Write the failing test** in `tests/test_shop_calling.py`:

```python
def test_workordercall_model_and_quote_columns(db):
    from app.models import (WorkOrder, WorkOrderCall, WorkOrderCallStatus,
                            WorkOrderQuote, WorkOrderServiceType)
    # minimal WorkOrder requires a unit; create a vehicle-less row is blocked by
    # ck_wo_has_unit, so attach a vehicle via existing helpers or set trailer_id.
    # (Use the same pattern tests/test_work_orders.py uses to make an order.)
    call = WorkOrderCall(work_order_id=..., phone="+15551234567",
                         engine="mock", status=WorkOrderCallStatus.QUEUED)
    db.add(call); db.flush()
    q = WorkOrderQuote(work_order_id=..., shop_name="X", eta_minutes=60,
                       distance_mi=12.5, work_order_call_id=call.id, rank=1)
    db.add(q); db.flush()
    assert call.status is WorkOrderCallStatus.QUEUED
    assert q.eta_minutes == 60 and q.rank == 1

def test_shop_call_settings_default_off():
    from app.config import Settings
    s = Settings()
    assert s.shop_call_enabled is False and s.shop_call_engine == "mock"
```

- [ ] **Step 2: Run it, confirm it fails** (`WorkOrderCall`/columns/settings don't exist).
Run: `.venv/Scripts/python -m pytest tests/test_shop_calling.py -q`

- [ ] **Step 3: Add the model.** In `models.py`, define `class WorkOrderCallStatus(str, enum.Enum)` with `QUEUED, DIALING, ANSWERED, NO_ANSWER, BUSY, FAILED, COMPLETED`. Define `class WorkOrderCall(Base)` `__tablename__ = "work_order_calls"` with: `id = pk()`, `work_order_id FK work_orders.id index`, `business_id FK businesses.id nullable`, `phone String(32)`, `engine String(16)`, `status str_enum(WorkOrderCallStatus) default QUEUED`, `started_at/ended_at DateTime(tz) nullable`, `duration_s Integer nullable`, `transcript Mapped[list|None] = mapped_column(JSON)`, `outcome Mapped[dict|None]` (dict auto-maps), `llm_usd Numeric/Integer nullable`, `tts_chars Integer nullable`, `created_at default utcnow`. Add the four new columns to `WorkOrderQuote`.

- [ ] **Step 4: Add settings.** In `config.py` add `shop_call_enabled: bool = False`, `shop_call_engine: str = "mock"`, `shop_call_max_shops: int = 5`. Add their UPPERCASE names to `backend/.env.example` with one-line comments.

- [ ] **Step 5: Run the test, confirm it passes.**

- [ ] **Step 6: Write the migration** `f6a7b8c9d0e1_shop_calling.py`: `revision="f6a7b8c9d0e1"`, `down_revision="e5f6a7b8c9d0"`. `upgrade()` creates `work_order_calls` and `op.add_column` the four `work_order_quotes` columns. `downgrade()` drops the four columns then drops `work_order_calls`. Match the existing migrations' style (look at `d4e5f6a7b8c9_business_truck_stop_amenities.py`).

- [ ] **Step 7: Validate reversibility on dev DB.**
Run (from `backend/`): `python -m alembic upgrade head && python -m alembic downgrade -1 && python -m alembic upgrade head`
Expected: all three succeed; head is `f6a7b8c9d0e1`.

- [ ] **Step 8: Commit** (`git add models.py config.py .env.example alembic/versions/f6a7b8c9d0e1_shop_calling.py tests/test_shop_calling.py`).

## Task 2: Shop discovery

**Files:**
- Create: `backend/app/services/shop_calling/__init__.py`, `discovery.py`
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Consumes: `geo.search_businesses`, `geo.resolve_query`, `WorkOrder`.
- Produces: `SERVICE_CATEGORY_MAP: dict[WorkOrderServiceType, dict]`; `ensure_location(db, wo) -> bool` (geocodes `location_text` into `wo.location_lat/lng` if missing; returns False if unresolvable); `find_candidate_shops(db, wo, *, max_shops: int, radius_steps=(50,100,150,300)) -> list[CandidateShop]` where `CandidateShop` is a dataclass `{business_id: uuid|None, name: str, phone: str, lat: float, lng: float, distance_mi: float}`. Only shops with a non-empty phone; dedupe by business_id; sorted by distance; stop once `max_shops` reached or steps exhausted.

- [ ] **Step 1: Write failing tests.** Seed `make_business` rows at known coords/categories/phones; a `WorkOrder` with a location.

```python
def test_find_candidate_shops_filters_by_service_and_phone(db):
    # tire shops within radius WITH phones are returned; a phoneless one and an
    # out-of-radius one are excluded; result sorted by distance, capped at max_shops.
    ...
def test_find_candidate_shops_expands_radius_until_enough(db):
    # only shops in the 100mi ring exist -> radius expands from 50 to 100 and finds them.
    ...
def test_ensure_location_geocodes_text_when_latlng_missing(db, monkeypatch):
    # wo.location_lat is None, location_text set; monkeypatch geo.resolve_query to a point
    # -> ensure_location returns True and fills wo.location_lat/lng.
def test_ensure_location_false_when_unresolvable(db, monkeypatch):
    # resolve_query returns {"mode":"none"} and no lat/lng -> returns False.
```

- [ ] **Step 2: Run, confirm failure.**

- [ ] **Step 3: Implement `discovery.py`.** `SERVICE_CATEGORY_MAP` maps each `WorkOrderServiceType` to a `SearchFilters` fragment — TIRE→`category="tire"` (and/or amenity `tire_change`/`tire_service`); TOWING→`category="towing"`; ROADSIDE→amenity `roadside`/`roadside_service` (or `emergency_only=True`); REPAIR/PM/INSPECTION→`category="truck_trailer"`/`mobile_mechanic`. `find_candidate_shops` loops `radius_steps`, calls `search_businesses(db, SearchFilters(lat, lng, radius_miles=step, sort="distance", limit=max_shops*3, **fragment))`, keeps rows with a phone, dedupes, computes `distance_mi` (haversine, or use the row's distance if `search_businesses` returns one), returns the nearest `max_shops`.

- [ ] **Step 4: Run, confirm pass.**

- [ ] **Step 5: Commit.**

## Task 3: Voice engine + mock

**Files:**
- Create: `backend/app/services/shop_calling/engine.py`
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Produces: `@dataclass CallContext(service_type, description, ai_analysis: dict|None, language: str, city: str|None, state: str|None, shop_name: str)`; `@dataclass CallOutcome(answered: bool, price_cents: int|None, eta_minutes: int|None, eta_text: str|None, notes: str|None, transcript: list|None, llm_usd: float, tts_chars: int)`; `class VoiceEngine(Protocol): def call_shop(self, phone: str, ctx: CallContext) -> CallOutcome`; `class MockEngine` (ctor takes a seed); `class RingCentralEngine` (raises `NotImplementedError` — Phase 2); `get_engine(settings) -> VoiceEngine`.

- [ ] **Step 1: Write failing tests.**

```python
def test_mock_engine_deterministic_under_seed():
    e1 = MockEngine(seed=7); e2 = MockEngine(seed=7)
    o1 = e1.call_shop("+15551230001", ctx_tire())
    o2 = e2.call_shop("+15551230001", ctx_tire())
    assert (o1.answered, o1.price_cents, o1.eta_minutes) == (o2.answered, o2.price_cents, o2.eta_minutes)

def test_mock_engine_price_in_service_range_when_answered():
    # a TIRE ctx that answers -> price in the design's tire band, eta_minutes set.
def test_mock_engine_can_return_no_answer():
    # across many seeds at least one no-answer (answered False, price/eta None).
def test_ringcentral_engine_not_implemented():
    import pytest
    with pytest.raises(NotImplementedError): RingCentralEngine().call_shop("+1", ctx_tire())
def test_get_engine_defaults_to_mock():
    assert isinstance(get_engine(settings_with(engine="mock")), MockEngine)
```

- [ ] **Step 2: Run, confirm failure.**

- [ ] **Step 3: Implement.** `MockEngine` uses a `random.Random(seed ^ hash(phone))` so results are stable per phone; per-service ranges from the spec (tire ~$450–750/30–90m; roadside ~$150–350/45–120m; towing ~$500–1200/45–90m; PM ~$250–500/120–240m; repair ~$300–1500/120–480m; inspection ~$75–150/60–120m); ~20% no-answer; `eta_text` a human string derived from `eta_minutes`; `llm_usd=0.0`, `tts_chars=0`, a one-line synthetic `transcript`. `get_engine` returns `MockEngine()` for `"mock"`, `RingCentralEngine()` for `"ringcentral"`.

- [ ] **Step 4: Run, confirm pass.**  — [ ] **Step 5: Commit.**

## Task 4: Ranking

**Files:** Create `backend/app/services/shop_calling/ranking.py`; Test `tests/test_shop_calling.py`.

**Interfaces:**
- Produces: `rank_quotes(items: list[RankInput], *, w_price=0.45, w_eta=0.35, w_dist=0.20, top=5) -> list[RankInput]` where `RankInput` has `price_cents, eta_minutes, distance_mi` (any may be None) and the function returns the input objects sorted best-first with a `.rank` (1-based) assigned; priced+timed items rank above those missing either; returns at most `top`.

- [ ] **Step 1: Write failing tests:** a cheaper+faster+closer item ranks #1; an item missing price sorts below fully-specified ones; `top` caps the list; weights shift order as expected (one assertion with hand-computed winner).
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement** min-max normalization per field across the set (guard divide-by-zero when all equal), `score = w_price*np + w_eta*ne + w_dist*nd` (lower is better), missing fields pushed last via a large penalty, assign `rank`, slice `top`.
- [ ] **Step 4: Run, confirm pass.** — [ ] **Step 5: Commit.**

## Task 5: Orchestrator

**Files:** Create `backend/app/services/shop_calling/orchestrator.py`; Modify `telegram.py` only for the `notify_tg_quotes_ready` import hook (defined in Task 7 — here call it best-effort if present); Test `tests/test_shop_calling.py`.

**Interfaces:**
- Consumes: `discovery.ensure_location`, `discovery.find_candidate_shops`, `engine.get_engine`, `ranking.rank_quotes`, work-order helpers `_transition`/`_event`.
- Produces: `run_quote_calls(db, wo_id, *, actor_id=None) -> QuoteRunSummary` with `{called: int, answered: int, quotes: int, no_quotes: bool, candidates_without_answer: list}`. Idempotent: if the order already has `WorkOrderCall` rows for this run (status not FAILED) it does not re-dial.

- [ ] **Step 1: Write failing tests** (mock engine, seeded):

```python
def test_run_quote_calls_creates_quotes_and_moves_to_quote_received(db):
    # order in looking_for_shop + nearby tire shops -> quotes created, each with a
    # WorkOrderCall row, order status == QUOTE_RECEIVED, quotes carry rank/distance/eta_minutes.
def test_run_quote_calls_no_answers_stays_looking_and_lists_numbers(db, monkeypatch):
    # force engine to all-no-answer -> no quotes, status stays LOOKING_FOR_SHOP,
    # summary.no_quotes is True and candidates_without_answer carries the phones,
    # a WorkOrderEvent note records "no quotes — manual".
def test_run_quote_calls_is_idempotent(db):
    # calling twice does not double the WorkOrderCall / WorkOrderQuote rows.
def test_run_quote_calls_422_path_when_no_location(db):
    # ensure_location False -> raises a clear error / returns a summary flagged unresolved
    # (endpoint layer converts to 422; orchestrator must not call shops).
```

- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement.** Load the WO; `ensure_location` (raise/flag if false); guard idempotency; `find_candidate_shops(max_shops=settings.shop_call_max_shops)`; `engine = get_engine(settings)`; for each candidate sequentially: write a `WorkOrderCall(status=DIALING)`, call `engine.call_shop`, update the call row (status/outcome/duration), and on an answered outcome add a `WorkOrderQuote` (shop_name always set from candidate name; price/eta_minutes/eta/distance/work_order_call_id), transitioning `LOOKING_FOR_SHOP → QUOTE_RECEIVED` on the first quote via `_transition`. After the loop: if any quotes, `rank_quotes` and persist `rank`; else write a `_event` note and keep the order in `LOOKING_FOR_SHOP`, returning `no_quotes=True` with the candidate phones. Best-effort call `notify_tg_quotes_ready` when `wo.tg_chat_id`. Commit.
- [ ] **Step 4: Run, confirm pass.** — [ ] **Step 5: Commit.**

## Task 6: Web API endpoints (flag-gated, additive)

**Files:** Modify `backend/app/api/work_orders.py`; Test `backend/tests/test_work_orders.py`.

**Interfaces:**
- Produces: `POST {BASE}/{id}/get-quotes`, `GET {BASE}/{id}/quotes`, `POST {BASE}/{id}/driver-accept/{quote_id}`; `_wo_out(detail=True)` gains `"shop_call_enabled": settings.shop_call_enabled`; quote serialization gains `rank`, `distance_mi`, `eta_minutes`.

- [ ] **Step 1: Write failing tests** (reuse `fleet_user`, `make_business`):

```python
def test_get_quotes_disabled_returns_404(client, db, monkeypatch):
    # shop_call_enabled False -> POST /get-quotes 404.
def test_get_quotes_requires_location(client, db, monkeypatch):
    # enabled, order without a resolvable location -> 422.
def test_get_quotes_then_list_shortlist(client, db, monkeypatch):
    # enabled + nearby shops + mock engine -> 200, order looking->quote_received,
    # GET /quotes returns ranked items with price/eta_minutes/distance/rank.
def test_driver_accept_commits_to_approved(client, db, monkeypatch):
    # accept one quote -> that ACCEPTED, others DECLINED, wo.business_id set,
    # status APPROVED, in one call.
def test_driver_accept_rejects_foreign_quote(client, db):
    # quote_id from another work order -> 404.
```

- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement.** Add a small `_require_shop_calls_enabled()` dependency/guard that raises 404 when `get_settings().shop_call_enabled` is false, used by all three. `get-quotes`: body `{call_type}`; `_own_wo`; allow status `OPEN` or `LOOKING_FOR_SHOP`; if `OPEN`, `_transition` to `LOOKING_FOR_SHOP`; run the orchestrator via `BackgroundTasks` (mock is fast; still background for parity), converting an unresolved-location result to `HTTPException(422)`; return `_wo_out(detail=True)`. `GET /quotes`: return the work order's quotes ordered by `rank` (nulls last) with the new fields + each quote's call status. `driver-accept/{quote_id}`: `_require_status(QUOTE_RECEIVED)`, `_own_quote`, set chosen `ACCEPTED` + others `DECLINED`, set `wo.business_id/shop_name`, `_transition(QUOTE_RECEIVED → APPROVED)`, best-effort Telegram confirm, commit. Extend `_wo_out` and the quote dict as above. **Do not touch** the existing `accept_quote`/`approve`.
- [ ] **Step 4: Run, confirm pass.** — [ ] **Step 5: Commit.**

## Task 7: Telegram integration

**Files:** Modify `backend/app/services/telegram.py`; Test `backend/tests/test_telegram_pti.py`.

**Interfaces:**
- Consumes: `orchestrator.run_quote_calls`, `WorkOrderQuote`.
- Produces: an inline "🔎 Find shops (AI quotes)" button appended in `_finish_request` (callback `wo:getquotes:<wo_id>`) **only when `shop_call_enabled`**; callback handlers for `wo:getquotes:<wo_id>` and `wo:accept:<wo_id>:<quote_id>`; `notify_tg_quotes_ready(chat_id, wo, quotes)`.

- [ ] **Step 1: Write failing tests** (follow `test_telegram_pti.py` update-simulation style): a `wo:getquotes` callback on a WO with nearby shops posts a shortlist message with per-shop accept buttons; a `wo:accept` callback commits (quote ACCEPTED, status APPROVED) and posts a confirmation; with the flag off, `_finish_request` adds no button.
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement.** In `_finish_request`, when `get_settings().shop_call_enabled`, append the inline button. In the callback dispatcher, handle the two new prefixes: `getquotes` runs `run_quote_calls` then `notify_tg_quotes_ready` (or a "couldn't reach shops, here are their numbers" message on `no_quotes`); `accept` performs the same commit as the web `driver-accept` (factor the commit into a shared helper both call, e.g. `commit_driver_quote(db, wo, quote)` in `work_orders.py`, so logic is not duplicated). `notify_tg_quotes_ready` formats the ranked quotes (price · ETA · distance) with one accept button each.
- [ ] **Step 4: Run, confirm pass.** — [ ] **Step 5: Commit.**

## Task 8: Web UI

**Files:** Modify `frontend/src/app/work-orders/[id]/page.tsx`, `frontend/src/lib/api.ts`.

**Interfaces:**
- Consumes: the Task 6 endpoints + `shop_call_enabled` on the WO detail.

- [ ] **Step 1: Add API client calls** in `api.ts`: `getQuotes(woId, callType)`, `listQuotes(woId)`, `driverAcceptQuote(woId, quoteId)` (follow the existing axios/fetch pattern in that file).
- [ ] **Step 2: Add UI** on the work-order detail page: when `wo.shop_call_enabled` and status is `open`/`looking_for_shop`, show a "Get AI quotes" button that calls `getQuotes` then polls `listQuotes`; render a ranked quotes panel (shop, price, ETA, distance, rank) with an "Accept" button per row that calls `driverAcceptQuote` and refreshes. Hide the whole block when `shop_call_enabled` is false. Follow the page's existing components/styling (see `AiTriagePanel.tsx` for the panel pattern). **Read `frontend/node_modules/next/dist/docs/` guidance before writing**, per `frontend/AGENTS.md`.
- [ ] **Step 3: Typecheck** `cd frontend && npx tsc --noEmit` → exit 0.
- [ ] **Step 4: Commit.**

## Task 9: End-to-end verification & docs

- [ ] **Step 1:** Full backend suite green: `cd backend && .venv/Scripts/python -m pytest -q`.
- [ ] **Step 2:** Seed-free manual check on dev: enable the flag, create a WO with a location near seeded shops, call `get-quotes`, confirm a ranked shortlist, accept one, confirm `approved`.
- [ ] **Step 3:** Flip `SHOP_CALL_ENABLED=false`, confirm endpoints 404 and the web button is gone (the rollback switch works).
- [ ] **Step 4:** Note the rollback procedure in the WO/README or the spec's rollout section; confirm `alembic downgrade -1` then `upgrade head` still clean.
- [ ] **Step 5:** Final commit; do not push/deploy until the owner approves (production push is gated).

---

## Self-review (done while writing)

- **Spec coverage:** discovery (Task 2), mock calling (Task 3), quotes+ranking (Task 4/5), both surfaces (Task 6–8), empty path + flag + reversibility (Tasks 1/5/6/9) all map to the spec. Phase 2 (RingCentral Node voice-service, compliance) is explicitly out of this plan.
- **Type consistency:** `CallContext`/`CallOutcome`/`CandidateShop`/`RankInput` names are used identically across Tasks 2–6; `WorkOrderCallStatus` values fixed in Task 1 and reused; router prefix `/api/fleet/work-orders` used in Tasks 6–8.
- **Review Focus:** flag-off 404 (Task 6 S1), no-location 422 (Task 2+6), no-answer path (Task 5), `ai_analysis` None (Task 3/5), commit semantics + foreign quote (Task 6), idempotency (Task 5) — each has a named test.
- **Reversibility:** flag default false, additive-only, reversible migration validated up/down/up, documented rollback — all in Global Constraints and Task 9.

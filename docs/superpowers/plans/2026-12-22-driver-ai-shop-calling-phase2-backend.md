# Driver AI shop-calling — Phase 2 backend (async path) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Python backend drive *real* shop calls asynchronously — dispatch call jobs to an external Node voice-service, accept itemized-quote results via a secured callback, and surface them through the existing ranked shortlist (web + Telegram) — all behind `SHOP_CALL_ENGINE=ringcentral`, with the mock engine and its inline path untouched.

**Architecture:** Phase 1's engine runs inline/synchronous (one request dials every shop). Phase 2 adds a parallel **async path** for the `ringcentral` engine: `get-quotes` creates one `WorkOrderCall(QUEUED)` per candidate and POSTs a job per shop to the voice-service, then returns immediately. The voice-service calls shops over minutes and POSTs each result back to `POST /api/internal/shop-calls/{call_id}/result`; the callback settles that call row, writes a `WorkOrderQuote(+breakdown)`, re-ranks, and notifies progressively. When the last outstanding call settles, the empty-path fallback (radius-expand once, else manual list) runs. The Node voice-service itself is Plan B; this plan tests against a stub.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, Pydantic v2 / pydantic-settings, httpx (already a dep), pytest. No new backend container (dispatch is a fast POST loop; callbacks land on the existing `api` service).

**Spec:** docs/superpowers/specs/2026-12-22-driver-ai-shop-calling-phase2-design.md

## Global Constraints

- Brand is **YourFleet / Fleet**, never "FleetCore".
- `get_settings()` is `@lru_cache`d — new settings need a process restart to take effect; tests set values via `monkeypatch.setattr` on the settings object (see `_enable` in `tests/test_shop_calling.py`).
- Secrets (`VOICE_SERVICE_TOKEN`, SIP creds) never printed/logged/committed; every new setting's NAME (never its value) is added to `backend/.env.example`. Phone numbers, transcripts, recordings are personal data — IDs only in logs.
- Reversibility is first-class: `SHOP_CALL_ENABLED=false` hides the whole feature (endpoints 404); `SHOP_CALL_ENGINE=mock` (default) keeps the Phase-1 inline path with zero behavior change. The `mock` path must remain byte-for-byte behaviorally identical.
- Schema changes are additive & nullable; the migration has a working `downgrade`.
- The migration's `down_revision` is `f6a7b8c9d0e1` (the Phase-1 head).
- All new quote money is integer cents; `breakdown.total_cents` mirrors into `WorkOrderQuote.price_cents` so ranking (price+ETA+distance) is unchanged.

## Review Focus

- **A result callback arrives for an already-terminal `call_id`** (voice-service retry) → must be a no-op, never a duplicate `WorkOrderQuote`. (Task 5)
- **A result callback arrives for an unknown / foreign `call_id`, or with a bad/missing bearer token** → 404 / 401, never writes. (Task 5)
- **The last outstanding call settles with zero quotes** → radius-expand fires exactly once and dials only never-called businesses; a second empty settle falls back to the manual list and does not expand again. (Task 6)
- **An external re-tap of get-quotes while a batch is live** (non-terminal `WorkOrderCall` rows exist) → no-op "calls in progress", never a second dispatch/double-dial. (Task 3)
- **A dialable number fails the allowlist/calling-hours gate** → it is skipped (not dialed), and a WO with every candidate skipped reports the empty path, not a crash. (Task 8)

---

## Task 1: Schema — breakdown + call recording columns + Telegram message id

**Files:**
- Modify: `backend/app/models.py` (WorkOrderQuote, WorkOrderCall, WorkOrder)
- Create: `backend/alembic/versions/a1b2c3d4e5f6_shop_calling_phase2.py`
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Produces: `WorkOrderQuote.breakdown: dict | None`; `WorkOrderCall.recording_path: str | None`, `.voice: str | None`, `.language: str | None`, `.stt_usd: float | None`; `WorkOrder.tg_quotes_msg_id: int | None`.

- [ ] **Step 1: Write the failing test** — extend the existing column-existence test style (see `test_workordercall_table_and_quote_columns_exist`).

```python
def test_phase2_columns_exist(db):
    from sqlalchemy import inspect
    insp = inspect(db.bind)
    quote_cols = {c["name"] for c in insp.get_columns("work_order_quotes")}
    call_cols = {c["name"] for c in insp.get_columns("work_order_calls")}
    wo_cols = {c["name"] for c in insp.get_columns("work_orders")}
    assert "breakdown" in quote_cols
    assert {"recording_path", "voice", "language", "stt_usd"} <= call_cols
    assert "tg_quotes_msg_id" in wo_cols
```

- [ ] **Step 2: Run it, verify it fails** — `pytest tests/test_shop_calling.py::test_phase2_columns_exist -v` → FAIL (columns missing).
- [ ] **Step 3: Add the mapped columns** in `models.py`: on `WorkOrderQuote` add `breakdown: Mapped[dict | None] = mapped_column(JSON)`; on `WorkOrderCall` add `recording_path: Mapped[str | None] = mapped_column(String(255))`, `voice: Mapped[str | None] = mapped_column(String(64))`, `language: Mapped[str | None] = mapped_column(String(8))`, `stt_usd: Mapped[float | None] = mapped_column(Float)`; on `WorkOrder` add `tg_quotes_msg_id: Mapped[int | None] = mapped_column(BigInteger)`.
- [ ] **Step 4: Write the Alembic migration** `a1b2c3d4e5f6_shop_calling_phase2.py`, `down_revision = "f6a7b8c9d0e1"`. `upgrade()` = five `op.add_column`s on the three tables; `downgrade()` drops all five. Follow the style of `f6a7b8c9d0e1_shop_calling.py`.
- [ ] **Step 5: Apply + verify** — the test suite's `db` fixture builds the schema from metadata, so Step 1 now passes; additionally run `alembic upgrade head` then `alembic downgrade -1` then `alembic upgrade head` against a scratch DB to prove the migration is reversible. Expected: no error, head returns to `a1b2c3d4e5f6`.
- [ ] **Step 6: Run** `pytest tests/test_shop_calling.py::test_phase2_columns_exist -v` → PASS.
- [ ] **Step 7: Commit** `feat(shop-calling): phase2 schema — quote breakdown, call recording/voice/lang/stt, tg msg id`.

---

## Task 2: Config — voice-service + allowlist + calling-hours settings

**Files:**
- Modify: `backend/app/config.py`
- Modify: `backend/.env.example`
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Produces on `Settings`: `voice_service_url: str = ""`, `voice_service_token: str = ""`, `shop_call_allowlist: str = ""` (comma E.164; empty = allowlist disabled), `shop_call_calling_hours: str = ""` (e.g. `"08:00-18:00"`; empty = always), `shop_call_max_call_s: int = 180`. Plus a helper `Settings.shop_call_allowlist_set -> set[str]` (parsed, normalized).

- [ ] **Step 1: Write the failing test.**

```python
def test_phase2_settings_defaults():
    from app.config import Settings
    s = Settings()
    assert s.voice_service_url == ""
    assert s.voice_service_token == ""
    assert s.shop_call_allowlist == ""
    assert s.shop_call_max_call_s == 180
    assert s.shop_call_allowlist_set == set()

def test_allowlist_parses_and_normalizes():
    from app.config import Settings
    s = Settings(shop_call_allowlist="+1 650 555 0001, +16505550002")
    assert s.shop_call_allowlist_set == {"+16505550001", "+16505550002"}
```

- [ ] **Step 2: Run it, verify it fails** — `pytest tests/test_shop_calling.py -k phase2_settings -v` → FAIL (attrs missing).
- [ ] **Step 3: Add the five fields + the `shop_call_allowlist_set` property** (strip spaces/dashes/parens, keep leading `+` and digits). Document the kill-switch / lru_cache note in a comment next to the existing shop_call comment block.
- [ ] **Step 4: Add NAMES to `backend/.env.example`** — `VOICE_SERVICE_URL=`, `VOICE_SERVICE_TOKEN=`, `SHOP_CALL_ALLOWLIST=`, `SHOP_CALL_CALLING_HOURS=`, `SHOP_CALL_MAX_CALL_S=180` (no real values).
- [ ] **Step 5: Run** `pytest tests/test_shop_calling.py -k phase2_settings -v` and `-k allowlist` → PASS.
- [ ] **Step 6: Commit** `feat(shop-calling): phase2 config — voice-service url/token, allowlist, calling hours`.

---

## Task 3: Voice-service dispatch client + async dispatch in the orchestrator

**Files:**
- Create: `backend/app/services/shop_calling/voice_client.py`
- Modify: `backend/app/services/shop_calling/orchestrator.py`
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Consumes: `find_candidate_shops`, `ensure_location`, `CandidateShop` (discovery.py); `WorkOrderCall`, `WorkOrderCallStatus`, `WorkOrder`, `WorkOrderStatus` (models.py); `get_settings()`.
- Produces:
  - `voice_client.dispatch_call(*, call_id: str, phone: str, context: dict, callback_url: str, settings) -> None` — POSTs `{call_id, phone_e164, context, callback_url, record, lang}` to `{voice_service_url}/calls` with `Authorization: Bearer {voice_service_token}`, short timeout; raises `VoiceDispatchError` on non-2xx/transport error.
  - `orchestrator.dispatch_quote_calls(db, wo_id, *, max_shops: int | None = None, callback_base: str) -> QuoteRunSummary` — the async counterpart of `run_quote_calls`: row-locks the WO, `ensure_location`, finds candidates, and for each candidate **with no existing WorkOrderCall row for this WO** creates a `WorkOrderCall(status=QUEUED, engine="ringcentral")`, flushes to get its id, builds the context dict, and calls `voice_client.dispatch_call`. Commits. A candidate whose `dispatch_call` raises is marked `FAILED` (not left QUEUED). Returns a summary with `called = number dispatched`.
  - `orchestrator._build_call_context(wo, cand) -> dict` — `{carrier_name, service_type, description, ai_analysis, questions}` where `questions` comes from `wo.ai_analysis.get("questions")` when present (None-safe), else `[]`.

- [ ] **Step 1: Write failing tests.** Use a fake dispatcher (monkeypatch `voice_client.dispatch_call`) so no HTTP happens.

```python
def test_dispatch_creates_queued_rows_and_posts_one_job_per_candidate(db, monkeypatch):
    # 3 candidate shops -> 3 QUEUED WorkOrderCall rows (engine="ringcentral"),
    # dispatch_call called once per candidate with that row's call_id.
    ...
    assert posted == 3
    assert {c.status for c in calls} == {WorkOrderCallStatus.QUEUED}

def test_dispatch_skips_businesses_already_called(db, monkeypatch):
    # Pre-insert a WorkOrderCall for one candidate business; dispatch must not
    # re-create or re-POST for it (per-(WO,business) dedupe).
    ...

def test_dispatch_marks_failed_when_voice_service_unreachable(db, monkeypatch):
    # dispatch_call raises VoiceDispatchError -> that call row ends FAILED, others proceed.
    ...
```

- [ ] **Step 2: Run them, verify they fail** — `pytest tests/test_shop_calling.py -k dispatch -v` → FAIL (functions missing).
- [ ] **Step 3: Implement `voice_client.py`** (httpx.Client, bearer header, `VoiceDispatchError`) and `dispatch_quote_calls` + `_build_call_context` in orchestrator.py. Reuse the Phase-1 row-lock idiom (`db.get(WorkOrder, wo_id, with_for_update=True)`) and `ensure_location`. Do **not** touch `run_quote_calls` (mock path stays as-is).
- [ ] **Step 4: Run** `pytest tests/test_shop_calling.py -k dispatch -v` → PASS.
- [ ] **Step 5: Commit** `feat(shop-calling): async dispatch + voice-service client`.

---

## Task 4: Result callback API — settle call, write itemized quote, re-rank

**Files:**
- Create: `backend/app/api/shop_calls_internal.py`
- Modify: `backend/app/main.py` (register the router)
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Consumes: `WorkOrderCall`, `WorkOrderCallStatus`, `WorkOrderQuote`, `WorkOrder`, `WorkOrderStatus`, `WorkOrderEvent` (models.py); `rank_quotes` (ranking.py); `get_settings()`.
- Produces: `router` mounted at prefix `/api/internal/shop-calls`, with:
  - `POST /{call_id}/result` — bearer-token auth (compare to `settings.voice_service_token`; 401 on mismatch, 404 when the feature is off). Body (Pydantic): `status`, `outcome`, `transcript: list | None`, `breakdown: dict | None`, `total_cents: int | None`, `eta_minutes: int | None`, `costs: {llm_usd, tts_chars, stt_usd} | None`, `recording_path: str | None`, `voice: str | None`, `language: str | None`. Behavior: load the call (404 if unknown); **if already terminal → 200 no-op** (idempotent retry); else settle the row (status from `outcome`, `ended_at`, transcript, costs, recording_path/voice/language); if a quote is present (answered + total) write `WorkOrderQuote(work_order_call_id=call.id, price_cents=total_cents, eta_minutes=…, breakdown=…, shop_name/business_id/distance_mi copied from the call)`, then re-rank all quotes for the WO (`rank_quotes`), transition LOOKING_FOR_SHOP→QUOTE_RECEIVED on the first quote, and call the completion hook (Task 6). Commit.
  - Helper `_require_voice_auth(authorization: str | None)` dependency.

- [ ] **Step 1: Write failing tests** via the FastAPI `TestClient` (see `tests/test_shop_calling.py` endpoint tests + `_enable`). Set `voice_service_token` via monkeypatch.

```python
def test_result_writes_quote_and_moves_to_quote_received(client, db, monkeypatch): ...
def test_result_rejects_bad_bearer(client, monkeypatch): ...            # 401
def test_result_404_when_feature_disabled(client, monkeypatch): ...     # 404
def test_result_unknown_call_id_404(client, db, monkeypatch): ...
def test_result_retry_on_terminal_call_is_noop(client, db, monkeypatch):  # no 2nd quote
    ...
```

- [ ] **Step 2: Run them, verify they fail** — `pytest tests/test_shop_calling.py -k result -v` → FAIL (404 route missing / wiring).
- [ ] **Step 3: Implement the router + register it** in `main.py` alongside the other routers. Reuse the Phase-1 `_sys_event` pattern (actor_id=None) for the status transition event. The completion hook call is a no-op import until Task 6 lands it; wire the import so Task 6 only fills the body.
- [ ] **Step 4: Run** `pytest tests/test_shop_calling.py -k result -v` → PASS.
- [ ] **Step 5: Commit** `feat(shop-calling): internal result callback — itemized quote + re-rank`.

---

## Task 5: Recording upload endpoint

**Files:**
- Modify: `backend/app/api/shop_calls_internal.py`
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Consumes: `get_settings().media_dir`; the audio-sniff idea from `work_orders._sniff` (here: accept `audio/wav` / `audio/mpeg`).
- Produces: `PUT /{call_id}/recording` (bearer-auth) — stores the uploaded audio under the shared media dir as `call-<token>.<ext>`, sets `WorkOrderCall.recording_path`, commits; returns `{recording_path}`. 404 on unknown call; 413/422 over size or wrong type. Max size = `MAX_CALL_RECORDING_BYTES = 25 * 1024 * 1024`.

- [ ] **Step 1: Write failing tests** — upload a tiny WAV header → stored + `recording_path` set; bad bearer → 401; unknown call → 404; oversize → 422/413.
- [ ] **Step 2: Run them, verify they fail.**
- [ ] **Step 3: Implement the endpoint** (mirror `upload_attachment`: bounded read, sniff, random filename, write to `media_dir`). The voice-service omits this call entirely when a recording was deleted on objection (design §recording-consent) — so a settled call with no recording is normal, not an error.
- [ ] **Step 4: Run the tests → PASS.**
- [ ] **Step 5: Commit** `feat(shop-calling): call-recording upload endpoint`.

---

## Task 6: Completion tracking — radius-expand once, else manual fallback

**Files:**
- Modify: `backend/app/services/shop_calling/orchestrator.py`
- Modify: `backend/app/api/shop_calls_internal.py` (call the hook)
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Consumes: `WorkOrderCall`, `WorkOrderCallStatus`, `WorkOrderQuote`, `WorkOrder` (models.py); `find_candidate_shops`, `DEFAULT_RADIUS_STEPS` (discovery.py); `dispatch_quote_calls` / `dispatch_call` (Task 3).
- Produces:
  - `orchestrator.outstanding_calls(db, wo_id) -> int` — count of `WorkOrderCall` rows for the WO still in `{QUEUED, DIALING}`.
  - `orchestrator.on_call_settled(db, wo, *, callback_base: str) -> None` — called by the result callback after each settle+commit. If `outstanding_calls > 0`, return (batch not done). If done and ≥1 quote → final notify (Task 7 hook), done. If done and **zero** quotes → if the WO has not yet expanded (no `WorkOrderEvent` note marker `"shop-call: radius expanded"`), dispatch a new batch over `find_candidate_shops` with a widened radius-step tuple to businesses **not already called**, writing the marker event; else run the Phase-1 manual-list fallback event + final notify.

- [ ] **Step 1: Write failing tests.**

```python
def test_outstanding_counts_only_queued_and_dialing(db): ...
def test_last_settle_with_quotes_does_not_expand(db, monkeypatch): ...
def test_last_settle_zero_quotes_expands_once_to_new_businesses(db, monkeypatch):
    # first empty completion -> dispatch_call invoked for NOT-yet-called shops; marker written.
def test_second_empty_completion_falls_back_to_manual_not_expand(db, monkeypatch):
    # marker already present -> no new dispatch; manual-list fallback event added.
```

- [ ] **Step 2: Run them, verify they fail.**
- [ ] **Step 3: Implement `outstanding_calls` + `on_call_settled`; wire the call** from the result callback (Task 4's placeholder import). The expansion dedupes on existing `WorkOrderCall.business_id` for the WO (same rule as Task 3).
- [ ] **Step 4: Run the tests → PASS.**
- [ ] **Step 5: Commit** `feat(shop-calling): async completion — radius-expand once then manual fallback`.

---

## Task 7: Telegram progressive shortlist (edit one message as quotes arrive)

**Files:**
- Modify: `backend/app/services/telegram.py` (TelegramClient + notifier)
- Test: `backend/tests/test_shop_calling.py` (or `test_telegram_pti.py` — keep with the shop-call tests)

**Interfaces:**
- Consumes: `WorkOrder.tg_quotes_msg_id` (Task 1); existing `notify_tg_quotes_ready`, `TelegramClient.send_inline`.
- Produces:
  - `TelegramClient.edit_inline(chat_id: int, message_id: int, text: str, rows: list[list[dict]]) -> None` — calls `editMessageText` with the inline keyboard; swallows HTTPError (best-effort, like the others).
  - `notify_tg_quotes_ready(wo, quotes, no_answer=None, *, client=None, db=None)` gains progressive behavior: when `wo.tg_quotes_msg_id` is set, **edit** that message with the current ranked shortlist; otherwise **send** it and persist the returned `message_id` into `wo.tg_quotes_msg_id` (needs `db` to commit; when `db` is None it falls back to Phase-1 send-only, preserving current callers).
  - `TelegramClient.send_inline` returns the sent `message_id` (currently returns None) so the first push can be captured.

- [ ] **Step 1: Write failing tests** with a fake client capturing `send_inline`/`edit_inline` calls.

```python
def test_first_quote_sends_and_stores_message_id(db): ...
def test_subsequent_quote_edits_same_message(db): ...
def test_notify_without_db_falls_back_to_send_only(db): ...   # Phase-1 callers unchanged
```

- [ ] **Step 2: Run them, verify they fail.**
- [ ] **Step 3: Implement `edit_inline`, make `send_inline` return the message id, and add the progressive branch** to `notify_tg_quotes_ready`. The result-callback (Task 4) passes `db=` so the real path is progressive; the mock-engine orchestrator keeps calling it as today (send-only).
- [ ] **Step 4: Run the tests → PASS.**
- [ ] **Step 5: Commit** `feat(shop-calling): progressive Telegram shortlist via editMessageText`.

---

## Task 8: Route get-quotes + Telegram button to the async path; allowlist + hours gate

**Files:**
- Modify: `backend/app/api/work_orders.py` (`get_quotes`)
- Modify: `backend/app/services/telegram.py` (`_cb_get_quotes`)
- Modify: `backend/app/services/shop_calling/orchestrator.py` (`dispatch_quote_calls` gate)
- Test: `backend/tests/test_shop_calling.py`

**Interfaces:**
- Consumes: `settings.shop_call_engine`, `settings.shop_call_allowlist_set`, `settings.shop_call_calling_hours`, `settings.frontend_url` (for `callback_base`); `dispatch_quote_calls`, `run_quote_calls`.
- Produces:
  - `orchestrator._dialable(phone: str, settings, *, now=None) -> bool` — True unless (allowlist non-empty and phone∉allowlist) or (calling_hours set and `now` local time outside the window). `dispatch_quote_calls` skips non-dialable candidates (no row, no POST).
  - `get_quotes` and `_cb_get_quotes`: when `settings.shop_call_engine == "ringcentral"` call `dispatch_quote_calls(..., callback_base=…)` and return the WO as "calls in progress" (status looking_for_shop, quotes may be empty); otherwise the existing inline `run_quote_calls`. The `callback_base` is `settings.voice_service_url`'s peer — i.e. the API's own public base; add a setting `public_api_base: str = ""` **only if** not already derivable — prefer reusing an existing base; if none exists, pass the request base URL. (Builder: pick the simplest correct source; a wrong guess only affects the callback URL the voice-service posts to.)

- [ ] **Step 1: Write failing tests.**

```python
def test_get_quotes_ringcentral_dispatches_not_inline(client, db, monkeypatch):
    # engine=ringcentral -> dispatch_quote_calls called, run_quote_calls NOT called.
def test_get_quotes_mock_still_runs_inline(client, db, monkeypatch):
    # engine=mock -> run_quote_calls called (Phase-1 unchanged).
def test_allowlist_blocks_non_listed_number(db, monkeypatch):
    # candidate phone not in allowlist -> not dispatched.
def test_calling_hours_blocks_outside_window(db, monkeypatch): ...
def test_relap_while_batch_live_is_noop(client, db, monkeypatch):
    # live QUEUED rows -> second get-quotes does not dispatch again.
```

- [ ] **Step 2: Run them, verify they fail.**
- [ ] **Step 3: Implement the engine branch + `_dialable` gate + the live-batch no-op** (reuse the existing-row check from Task 3; "live" = any row in QUEUED/DIALING). Keep the mock path call sites identical.
- [ ] **Step 4: Run** `pytest tests/test_shop_calling.py -v` (whole file) → PASS, and confirm the Phase-1 tests in it still pass.
- [ ] **Step 5: Commit** `feat(shop-calling): route to async engine + allowlist/hours gate`.

---

## Task 9: Deploy wiring — compose env for the async backend

**Files:**
- Modify: `docker-compose.yml` (api + telegram-bot `environment:` blocks)
- Modify: `docs/superpowers/specs/2026-12-22-driver-ai-shop-calling-phase2-design.md` (tick the rollout/rollback notes if anything shifted)
- Test: manual (compose config), documented in the task.

**Interfaces:** none (ops config).

- [ ] **Step 1:** Add to **both** the `api` and `telegram-bot` `environment:` blocks: `VOICE_SERVICE_URL: ${VOICE_SERVICE_URL:-}`, `VOICE_SERVICE_TOKEN: ${VOICE_SERVICE_TOKEN:-}`, `SHOP_CALL_ALLOWLIST: ${SHOP_CALL_ALLOWLIST:-}`, `SHOP_CALL_CALLING_HOURS: ${SHOP_CALL_CALLING_HOURS:-}`, `SHOP_CALL_MAX_CALL_S: ${SHOP_CALL_MAX_CALL_S:-180}`. (The existing `SHOP_CALL_ENABLED/ENGINE/MAX_SHOPS` lines stay.) The Node `voice-service` container itself is **Plan B** — do not add it here.
- [ ] **Step 2: Verify** `docker compose config` parses and shows the new vars under both services (run locally, not against prod).
- [ ] **Step 3: Commit** `chore(deploy): compose env for phase2 async shop-calling (backend side)`.

---

## Self-Review

**1. Spec coverage:** async dispatch (T3), callback + itemized quote (T4), recording (T5), completion/radius-expand/manual (T6), progressive notify web+TG (T7, web already polls), engine switch + allowlist + hours (T8), schema breakdown (T1), config incl. token/allowlist (T2), reversibility (mock path untouched across all tasks; T8 keeps inline call sites identical), deploy wiring (T9). The Node voice-service, SIP creds, Deepgram/Claude/ElevenLabs loop, AI-disclosure/recording-consent opening line, and the voice-service container are **Plan B** (stated in the header) — not gaps in this plan.

**2. Step scan:** each code step gives a signature + file; test steps give names + the asserted behavior; no step carries a body the signature+test determine. The one open builder choice (callback_base source, T8 step) is explicitly flagged as decidable with a stated blast radius.

**3. Type consistency:** `dispatch_call(call_id,…)`, `dispatch_quote_calls(…, callback_base=)`, `on_call_settled(db, wo, *, callback_base=)`, `_dialable(phone, settings, *, now=)`, `outstanding_calls(db, wo_id)`, `edit_inline(chat_id, message_id, text, rows)`, `breakdown`/`recording_path`/`tg_quotes_msg_id` — names identical across T1→T8. `total_cents→price_cents` mirror stated in Global Constraints and T4.

**4. Review Focus:** terminal-retry no-op (T4 test), bad/foreign bearer+call (T4 tests), zero-quote expand-once (T6 tests), live-batch re-tap no-op (T8 test), allowlist/hours skip without crash (T8 tests). All five have owning tests.

**5. Proportion:** signatures + test names, not bodies; the plan is shorter than the code it will produce. Good.

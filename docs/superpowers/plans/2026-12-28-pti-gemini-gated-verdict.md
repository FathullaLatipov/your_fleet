# PTI Gemini-gated verdict — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Telegram PTI pass/fail verdict decided by Gemini's per-item analysis (plus the driver's flags), delivered to the driver as a specific, advisory message after analysis.

**Architecture:** A pure verdict core (`app/services/pti.py`) computes the result + message body from the inspection items. A background `finalize_pti(pti_id)` runs Gemini (reusing the existing photo/video fill logic), computes the verdict, persists `result`/`defect_count`, and pushes the message to the chat. Triggers schedule it off the request/poll path: the mini-app submit via FastAPI `BackgroundTasks`, the bot walk-around-clip path via a daemon thread.

**Tech Stack:** Python, FastAPI, SQLAlchemy, httpx (Gemini REST), pytest.

**Spec:** docs/superpowers/specs/2026-12-28-pti-gemini-gated-verdict-design.md

## Global Constraints

- **No DB migration.** Reuse `PreTripInspection.result` / `defect_count` / `items`.
- `result` stays `String(8)` and in `{pass, fail}`. Unverifiable-only ⇒ `fail`.
- `result == "pass"` **iff** `defect_count == 0`; `defect_count` = failing + unverified parts.
- A part **fails** if `status == "defect"` OR `item["ai"]["defect"]` is true (any severity — minor included).
- A part is **unverified** (not a pass — FAIL-CLOSED) if not failing AND any of: `status == "skipped"` (both modes); photo mode has no photos; `ai_ran is True` and `item["ai"].get("matches") is not True` (both modes — missing read / missing field / `False` all count as not confirmed). When Gemini did not run, do not mark parts unverified on AI grounds — fall back to driver flags. `pti_verdict(items, mode, ai_ran, required_items=None)`: a required part absent from `items` ⇒ uncaptured; empty `items` ⇒ fail; unknown `mode` ⇒ `ValueError`.
- **`InspectionDefect` creation is unchanged** (driver-confirmed only; Gemini stays a suggestion). Do not write vehicle defect rows from Gemini.
- Verdict wording is **advisory** ("AI pre-trip check", "not an official DOT inspection"). Never assert official DOT compliance.
- **Never block the driver on Gemini:** if Gemini is unconfigured/fails, post the driver-flag verdict with an "AI check unavailable" note.
- No PII in messages; HTML-escape every driver/AI string placed into the HTML message.
- Brand is **YourFleet / Fleet**, never "FleetCore".
- Full backend suite stays green; report exact test deltas.

## Review Focus

- Gemini returns `None` / unconfigured → a fallback verdict is still posted (no silent drop, no crash). — Task 2 test.
- A re-sent walk-around clip → `finalize_pti` posts exactly once (idempotency guard). — Task 2 test.
- Video part never appears (`matches is False`) with no defects → RESHOOT message, `result == "fail"`. — Task 1 + Task 2 tests.
- Mixed defects + unverified parts → FAIL message shows both sections. — Task 1 test.
- Driver OK but Gemini defect → FAIL (override); driver defect but Gemini clean → FAIL (driver honored). — Task 1 test.

---

## File Structure

- Create: `backend/app/services/pti.py` — pure verdict core + message body.
- Create: `backend/tests/test_pti_verdict.py` — unit tests for the core.
- Modify: `backend/app/api/tg.py` — `finalize_pti`, reuse of AI-fill, submit wiring, drop immediate `_post_back` for the verdict.
- Modify: `backend/app/services/telegram.py` — `_handle_video` schedules `finalize_pti` (daemon thread) + ack; remove the immediate `post_video_result` verdict post.
- Modify/Create tests: `backend/tests/test_tg_webapp.py` / `backend/tests/test_telegram_pti.py` (follow existing fixtures) for Task 2 and Task 3.

---

### Task 1: Pure verdict core (`app/services/pti.py`)

**Files:**
- Create: `backend/app/services/pti.py`
- Test: `backend/tests/test_pti_verdict.py`

**Interfaces:**
- Produces:
  - `@dataclass Verdict: result: str; failing: list[dict]; uncaptured: list[str]; defect_count: int; ai_ran: bool`
    (each `failing` item = `{"label": str, "reason": str, "severity": str}`)
  - `pti_verdict(items: list[dict], mode: str, ai_ran: bool, required_items: list[dict] | None = None) -> Verdict` (fail-closed; `required_items` = the canonical 10 parts, passed by Task 2 as `tg.PTI_ITEMS`)
  - `verdict_body(v: Verdict) -> str` — the HTML status block (status line + bullet sections + advisory line + optional AI-unavailable note). HTML-escapes every label/reason.
- Consumes: nothing (no imports from tg/telegram/gemini/db).

- [ ] **Step 1: Write failing tests** in `test_pti_verdict.py`:
  - `test_pass_when_all_ok_and_captured` — all `status=="ok"` with photos (photo) / `ai.matches True` (video), `ai_ran=True` → `result=="pass"`, `defect_count==0`.
  - `test_driver_defect_fails` — one `status=="defect"` → `result=="fail"`, that label in `failing` with `severity=="major"`, reason = its note.
  - `test_gemini_defect_overrides_driver_ok` — item `status=="ok"`, `ai={"defect":True,"severity":"minor","description":"worn tread","matches":True}` → `fail`, label in `failing`, `severity=="minor"`, reason=="worn tread".
  - `test_video_uncaptured_is_reshoot` — mode `"video"`, item `ai={"defect":False,"matches":False}`, no defects elsewhere → `fail`, label in `uncaptured`, `failing==[]`.
  - `test_photo_skipped_or_no_photo_is_uncaptured` — mode `"photo"`, item `status=="skipped"` (and an item with no photos) → in `uncaptured`.
  - `test_ai_not_run_video_not_marked_uncaptured` — mode `"video"`, `ai_ran=False`, items ok, no `ai` keys → `pass` (no AI-based uncaptured).
  - `test_defect_count_and_result_consistent` — mix of 1 defect + 1 uncaptured → `defect_count==2`, `result=="fail"`.
  - `test_verdict_body_fail_lists_each_part_html_escaped` — body contains `❌`, each failing label + reason, and a reason with `<`/`&` is escaped.
  - `test_verdict_body_reshoot_and_pass_and_unavailable` — reshoot body has `⚠️` + each label; pass body has `✅` + the advisory line; `ai_ran=False` body carries the "AI check unavailable" note.
- [ ] **Step 2: Run the tests, verify they fail** (`pytest backend/tests/test_pti_verdict.py -v`). Expected: ImportError / assertion failures.
- [ ] **Step 3: Implement** `Verdict`, `pti_verdict`, `verdict_body` per the Global Constraints and the spec's wording section. Keep it pure.
- [ ] **Step 4: Run the tests, verify they pass.**
- [ ] **Step 5: Commit.**

---

### Task 2: `finalize_pti` background function (`app/api/tg.py`)

**Files:**
- Modify: `backend/app/api/tg.py`
- Test: `backend/tests/test_tg_webapp.py` (or a new `test_pti_finalize.py`, following the repo's PTI test fixtures)

**Interfaces:**
- Consumes: `app.services.pti.pti_verdict`, `verdict_body`; existing `gemini.analyze_photo` / `analyze_video`; existing per-item AI-fill logic (`_analyze_pti` / `_analyze_pti_video`); `tg.make_client` + `tg.post_result`; `report_sig`.
- Produces: `finalize_pti(pti_id) -> None` — load inspection; fill `items[].ai` via Gemini when configured (set `ai_ran`); compute verdict; set `pti.result`/`pti.defect_count`; commit; build `verdict_body(v)` + the existing header/report-link and post to `pti.chat_id`. At-most-once per inspection.

- [ ] **Step 1: Write failing tests** (stub `gemini.analyze_photo`/`analyze_video` via monkeypatch; capture posts by stubbing `tg.make_client`/`post_result`):
  - `test_finalize_posts_fail_with_gemini_defect` — photo inspection, a part gets a Gemini defect → posted text has `❌` + the part; `pti.result=="fail"`, `defect_count>=1`.
  - `test_finalize_gemini_unconfigured_fallback` — `gemini.is_configured()` false → posts a verdict from driver flags + "AI check unavailable"; does not raise.
  - `test_finalize_video_runs_analysis_then_posts` — video inspection with a stubbed `analyze_video` finding → items get `ai`, verdict posted; proves the video path analyzes (the latent bug).
  - `test_finalize_idempotent_single_post` — calling `finalize_pti` twice for one inspection posts once.
  - `test_finalize_result_defect_count_consistent` — `result=="pass"` iff `defect_count==0`.
- [ ] **Step 2: Run tests, verify they fail.**
- [ ] **Step 3: Implement** `finalize_pti`: dispatch AI-fill by `pti.mode`; `ai_ran` true only on a usable Gemini answer; compute + persist verdict; compose and post the message. Idempotency: a persisted/in-process guard safe for the single-process bot (document the choice); the DB write is itself idempotent (recomputes the same verdict).
- [ ] **Step 4: Run tests, verify they pass; run the PTI suite.**
- [ ] **Step 5: Commit.**

---

### Task 3: Wire triggers (submit + bot clip) & drop the immediate verdict post

**Files:**
- Modify: `backend/app/api/tg.py` (`submit`)
- Modify: `backend/app/services/telegram.py` (`_handle_video`, `post_video_result`)
- Test: `backend/tests/test_tg_webapp.py`, `backend/tests/test_telegram_pti.py`

**Interfaces:**
- Consumes: `finalize_pti` (Task 2).
- Produces: submit schedules `finalize_pti` via `BackgroundTasks` and sends the "🔎 Analyzing…" ack (when `chat_id` and not awaiting video), instead of `_post_back`; the HTTP response keeps its fields plus `"analyzing": bool`. `_handle_video` sends the ack and starts `finalize_pti` in a `threading.Thread(daemon=True)` (bot is a single sync poll loop), and no longer calls the immediate `post_video_result`.

- [ ] **Step 1: Write failing tests:**
  - `test_submit_schedules_finalize_and_acks` — a photo submit with a chat sends the analyzing ack and schedules `finalize_pti` (monkeypatch it to record the call); it does **not** call `_post_back`; response has `"analyzing": true` when Gemini is configured.
  - `test_submit_awaiting_video_defers` — video mode with no clip yet → no finalize scheduled, `awaiting_video` true (unchanged).
  - `test_handle_video_starts_finalize_thread_and_acks` — sending a clip attaches it, sends the ack, and triggers `finalize_pti` (monkeypatch to record), without the old immediate driver-flag verdict post.
- [ ] **Step 2: Run tests, verify they fail.**
- [ ] **Step 3: Implement** the wiring; remove the immediate verdict post from `post_video_result`/`_handle_video` and the `_post_back` verdict call in `submit` (keep `_post_back` only if still used elsewhere; otherwise fold into `finalize_pti`).
- [ ] **Step 4: Run the full backend suite; report deltas.**
- [ ] **Step 5: Commit.**

# Driver AI PTI — Gemini-gated verdict (design)

**Written for:** the implementer of this change (and the owner reviewing it).

**Status:** approved 2026-12-28.

## Intent / why

The Telegram pre-trip inspection (PTI) bot asks the driver to inspect 10 parts
of the truck (photo mode: 3 photos/part; video mode: one walk-around clip). Today
the **pass/fail verdict is computed only from the driver's own checkboxes**
(`result = "fail"` iff the driver flagged a part or tapped "found issue" —
`backend/app/api/tg.py:342`). Gemini runs **in the background as manager-only
suggestions** (`_analyze_pti` / `_analyze_pti_video`): its findings are attached
to the report for a human to confirm, are **never shown to the driver, and do not
affect the verdict**. So a truck with an AI-visible defect the driver didn't flag
is still reported to the driver as "✅ All clear."

The owner wants the opposite: **Gemini should gate the verdict.** If any one of
the 10 parts is defective (or cannot be verified), the bot must tell the driver up
front that the inspection **won't pass PTI / isn't DOT-compliant**, and name
exactly which parts and why — as an advisory AI check.

Decisions taken with the owner (2026-12-28):
1. **Gemini overrides** — a Gemini-detected defect is a FAIL even if the driver
   marked the part OK; driver-flagged defects still count.
2. **Any defect fails** — minor or major; any defect ⇒ won't pass.
3. **Unverifiable part ⇒ not passed, reshoot** — if a part isn't clearly shown
   (video `matches=false`, or photo-mode skipped/no photo), the inspection is not
   a pass; the bot asks the driver to redo and names the missing parts.

## Goals

- Compute the verdict **after** Gemini analysis, from Gemini findings **and**
  driver flags.
- Any defective part (driver-flagged OR Gemini `defect=true`, any severity) ⇒ FAIL.
- Any unverifiable part (video `matches=false`; photo-mode `skipped` / no photo)
  ⇒ not a pass; the driver is asked to reshoot those parts.
- The bot messages the driver the **specific** failing / unverified parts with
  short reasons, worded as an **advisory AI check** (explicitly not an official
  DOT inspection).
- Works for both photo and video modes.
- Fix a latent bug: on the production path (walk-around clip sent to the bot chat,
  not inline in the mini-app submit) `_analyze_pti_video` is **never scheduled**
  today, so video inspections get no AI pass at all.
- Robust to Gemini being unavailable: fall back to the driver-flag verdict with a
  clear "AI check unavailable" note; never block the driver.

## Non-goals / anti-goals

- **Do not change `InspectionDefect` creation.** Permanent per-vehicle defect
  records stay **driver-confirmed only** (Gemini stays a suggestion the manager
  confirms, as today). Auto-writing vehicle defect rows from AI would pollute the
  truck's maintenance history with false positives. The verdict message is
  Gemini-driven; the permanent record is not — this boundary is deliberate.
- **Not an official DOT certification.** Wording stays advisory; a passed AI check
  is not a legal statement of DOT compliance (the carrier remains responsible).
- **No frontend changes required.** The Telegram chat is the verdict channel; the
  mini-app and the web `/tg/report` page are untouched. The mini-app submit
  response keeps its current shape (a provisional, driver-flag result); the
  authoritative verdict arrives in chat.
- **No DB migration.** Reuse `result` / `defect_count` / `items`. `result` stays
  within its `String(8)` column and within `{pass, fail}` (no third enum value).

## Constraints

- `PreTripInspection.result` is `String(8)` and consumers (web report) switch on
  `{pass, fail}`. Keep it binary: **unverifiable-only ⇒ `fail`**, distinguished
  only in the chat message (a "reshoot" message vs a "defect" message).
- Keep `result` and `defect_count` consistent: `defect_count` = count of all
  non-OK parts (defects + unverified); `result == "pass"` iff `defect_count == 0`.
  The web report's "N issue(s)" line stays truthful without any frontend edit.
- Gemini latency forces background processing: video via the File API polls up to
  ~120 s; photo mode is up to ~30 `analyze_photo` calls. The verdict is therefore
  computed in a **background task and pushed to the chat**, never synchronously in
  the mini-app HTTP request (it would time out).
- Personal data: inspection media handling is unchanged. The verdict message uses
  only part labels + Gemini's short defect phrases — no PII. HTML-escape every
  label/description placed into the HTML message.

## Approaches considered

1. **Synchronous in the submit request.** Rejected — 10–120 s of Gemini would time
   out the mini-app HTTP request.
2. **Keep Gemini as suggestions; just append AI notes to the existing immediate
   message.** Rejected — the verdict still wouldn't reflect Gemini (doesn't meet
   the ask), and in video mode the clip/analysis isn't ready when the message is
   sent.
3. **(Chosen) "Analyze → verdict → push".** Send an immediate "🔎 Analyzing…" ack,
   run Gemini in a background task, compute a shared verdict, persist it, then push
   the detailed verdict message to the chat. Reuses the existing `BackgroundTasks`
   + chat post-back infrastructure. It is the only viable shape given the latency.

## Decided design

### New module `app/services/pti.py` (pure, unit-testable)

- `pti_verdict(items: list[dict], mode: str, ai_ran: bool) -> Verdict`
  - A part **fails** if `status == "defect"` OR `item.get("ai", {}).get("defect")`
    is true (any severity).
  - A part is **unverified** (not a pass — fail-closed) if it is not failing AND
    ANY of:
    - `status == "skipped"` (both modes);
    - photo mode: it has no photos;
    - `ai_ran is True` and `item["ai"].get("matches") is not True` (both modes) —
      a missing `ai` read, a missing `matches` field, or `matches == False` all
      count as NOT positively confirmed. When `ai_ran` is false (Gemini off/
      failed), parts are not marked unverified on AI grounds — fall back to
      driver flags only.
  - `pti_verdict(items, mode, ai_ran, required_items=None)` also marks any
    required part (`required_items`, the canonical 10) absent from `items` as
    uncaptured; an empty `items` ⇒ fail; an unknown `mode` ⇒ `ValueError`.
  - `result = "pass"` if no failing and no unverified parts, else `"fail"`.
  - Returns `Verdict(result, failing=[{label, reason, severity}], uncaptured=[label],
    defect_count=len(failing)+len(uncaptured), ai_ran)`. `reason` is the driver note
    or Gemini `description`; `severity` is Gemini's or `"major"` for a driver flag.
- `verdict_message(pti, verdict) -> str` — builds the HTML chat message (see
  wording below). Pure given the pti fields it reads + the verdict.

### `app/api/tg.py`

- `finalize_pti(pti_id)` — one background function (replaces the split
  analyze/post-back for the verdict):
  1. Load the inspection. If already finalized (see idempotency), return.
  2. If Gemini is configured: run `analyze_photo` per photographed part (photo
     mode) or `analyze_video` (video mode) and attach findings to `items[].ai`
     (reuse the existing `_analyze_pti` / `_analyze_pti_video` fill logic). Set
     `ai_ran` accordingly (true only if a usable answer came back).
  3. Compute `pti_verdict`; set `pti.result` and `pti.defect_count`; commit.
  4. Push `verdict_message` to `pti.chat_id` via `tg.post_result`.
- `submit`: after saving, when `chat_id` and not awaiting a video, send the
  "🔎 Analyzing…" ack to the chat and schedule `finalize_pti` **instead of**
  `_post_back`. The HTTP response keeps its current fields (provisional
  driver-flag `result`), plus `"analyzing": <bool>`.
- `telegram.py._handle_video`: after `attach_walkaround`, send the ack and schedule
  `finalize_pti` (this both fixes the missing video analysis and moves the verdict
  to after analysis). `post_video_result`'s immediate driver-flag post is removed.
- Gemini not configured / failed: `finalize_pti` still computes the verdict from
  driver flags, appends an "AI check unavailable" line, and posts it.

### Idempotency

`finalize_pti` must post at most once per inspection. Use a lightweight guard
without a new column: skip if the inspection already carries a finalized marker
(e.g. a sentinel key in `items`/a set `result` combined with a module-level
"posted" guard is insufficient across workers — prefer a persisted marker inside
the JSON `items` blob, e.g. `pti.items`-level is awkward; instead store a boolean
in a reused field). **Builder decision point:** pick the simplest persisted,
single-process-safe marker (the bot runs as a single long-polling process, so a
persisted boolean is enough); document the choice. A second walk-around clip for
the same inspection should not double-post.

### Message wording (advisory)

- **FAIL (defects):**
  `❌ This inspection won't pass PTI (not DOT-compliant).` then `Issues found:` and
  one bullet per failing part: `• <label> — <reason> (<minor|major>)`. If there are
  also unverified parts, add a `Also couldn't verify:` section.
- **RESHOOT (fail, unverified only):**
  `⚠️ Couldn't verify these parts — please redo the inspection and capture:` then
  one bullet per part: `• <label>`.
- **PASS:** `✅ Passed the AI pre-trip check.` + a dim line
  `Advisory AI review — not an official DOT inspection.`
- **Gemini unavailable:** append `(AI check unavailable — verdict from the driver's
  checklist only.)`
- Keep the existing `<b>Pre-trip/Post-trip inspection done</b> — Unit #… · <driver>`
  summary line and the read-only report link, as today.

## What's left to the builder

- Exact final message strings (follow the wording above; keep labels/descriptions
  HTML-escaped).
- The idempotency marker choice (above) + a test that a double finalize posts once.
- Test fixtures that stub `gemini.analyze_photo` / `analyze_video` to return
  defect / clean / unverified / None, and assert the verdict + message.

## Review focus

- Gemini-down path still posts a verdict (no silent drop; no crash).
- `finalize_pti` posts at most once (idempotent) even on a re-sent clip.
- `result` / `defect_count` stay consistent (`pass` ⇔ `defect_count == 0`).
- No PII in the message; every driver/AI string HTML-escaped.
- `InspectionDefect` creation is unchanged (still driver-confirmed only).
- Video-mode production path (clip via bot chat) now actually runs the analysis.

"""Map a finished call into the backend's shop-call result body (pure, no I/O)."""
from __future__ import annotations

import re

_OUTCOMES = {"quoted", "no_quote", "declined", "callback_requested", "wrong_number", "no_answer",
             "busy", "failed"}


# The backend's limits (ShopCallResultIn, the Integer columns, the 100_000_000-cent cap
# used for prices elsewhere): past them the whole result would be refused.
ETA_TEXT_MAX = 128
NOTE_MAX = 2000
TOTAL_CENTS_MAX = 100_000_000
ETA_MINUTES_MAX = 60 * 24 * 60
_DIGITS = re.compile(r"\d{1,3}(,\d{3})+|\d+")


def _whole(value, cap: int) -> int | None:
    """A whole number from 0 to `cap` from what Claude wrote (record_quote is not a
    strict tool): 40000, 40000.0, "40000", "40,000" -> 40000. Anything ambiguous (a
    fraction, "400.50", "40,00") or out of range -> None: a misheard amount is left
    out, never rounded or sent."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not _DIGITS.fullmatch(text):
            return None
        value = int(text.replace(",", ""))
    elif isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    if isinstance(value, int) and 0 <= value <= cap:
        return value
    return None


def _last(actions: list[dict], name: str) -> dict | None:
    for a in reversed(actions):
        if a.get("name") == name:
            return a.get("input") or {}
    return None


def _last_index(actions: list[dict], name: str) -> int:
    return max((i for i, a in enumerate(actions) if a.get("name") == name), default=-1)


def build_result(actions: list[dict], transcript: list[dict], report: dict,
                 *, answered: bool, voicemail: bool) -> dict:
    costs = {
        "llm_usd": report.get("claude_usd", 0.0),
        "tts_chars": report.get("tts_chars", 0),
        "stt_usd": report.get("stt_usd", 0.0),
    }
    result: dict = {"transcript": transcript, "costs": costs}

    if voicemail or not answered:
        return {"outcome": "no_answer", **result}

    set_outcome = _last(actions, "set_outcome") or {}
    # record_quote nests the itemized quote under "breakdown" (SHOP_TOOLS input_schema);
    # unwrap it so total_cents et al. are read off the quote itself, not the wrapper.
    raw_quote = _last(actions, "record_quote")
    breakdown = raw_quote.get("breakdown") if isinstance(raw_quote, dict) else None
    if not isinstance(breakdown, dict):
        breakdown = {}
    outcome = set_outcome.get("outcome")
    if outcome not in _OUTCOMES or outcome == "no_answer":
        outcome = "quoted" if breakdown else "no_quote"
    if outcome == "quoted" and not breakdown:
        outcome = "no_quote"

    out = {"outcome": outcome, **result}
    if outcome == "quoted":
        out["breakdown"] = breakdown
        for key, cap in (("total_cents", TOTAL_CENTS_MAX), ("eta_minutes", ETA_MINUTES_MAX)):
            number = _whole(breakdown.get(key), cap)
            if number is not None:
                out[key] = number
        if isinstance(breakdown.get("earliest_service"), str) and breakdown["earliest_service"]:
            out["eta_text"] = breakdown["earliest_service"][:ETA_TEXT_MAX]
    note = set_outcome.get("note")
    # The shop kept talking after the outcome was set and the quote was updated (test
    # call 3: warranty and start date came last): the outcome's note is older than the
    # quote, so the quote's own notes describe it, not "warranty length not given".
    later = breakdown.get("availability_notes")
    if _last_index(actions, "record_quote") > _last_index(actions, "set_outcome") and (
        isinstance(later, str) and later.strip()
    ):
        note = later
    if isinstance(note, str) and note:
        out["note"] = note[:NOTE_MAX]
    return out

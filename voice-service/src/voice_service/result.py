"""Map a finished call into the backend's shop-call result body (pure, no I/O)."""
from __future__ import annotations

_OUTCOMES = {"quoted", "no_quote", "declined", "callback_requested", "wrong_number", "no_answer",
             "busy", "failed"}


# The backend's limits (ShopCallResultIn): longer texts would get the whole result refused.
ETA_TEXT_MAX = 128
NOTE_MAX = 2000


def _whole(value) -> int | None:
    """A non-negative whole number from what Claude wrote (record_quote is not a strict
    tool): 40000, 40000.0, "40000" -> 40000. Anything else -> None, never sent."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip().replace(",", ""))
        except ValueError:
            return None
    if isinstance(value, int | float) and value == value and value >= 0 and value < 1e12:
        return int(value)
    return None


def _last(actions: list[dict], name: str) -> dict | None:
    for a in reversed(actions):
        if a.get("name") == name:
            return a.get("input") or {}
    return None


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
        for key in ("total_cents", "eta_minutes"):
            number = _whole(breakdown.get(key))
            if number is not None:
                out[key] = number
        if isinstance(breakdown.get("earliest_service"), str) and breakdown["earliest_service"]:
            out["eta_text"] = breakdown["earliest_service"][:ETA_TEXT_MAX]
    if isinstance(set_outcome.get("note"), str) and set_outcome["note"]:
        out["note"] = set_outcome["note"][:NOTE_MAX]
    return out

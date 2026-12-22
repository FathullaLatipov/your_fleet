"""Map a finished call into the backend's shop-call result body (pure, no I/O)."""
from __future__ import annotations

_OUTCOMES = {"quoted", "no_quote", "declined", "callback_requested", "wrong_number", "no_answer",
             "busy", "failed"}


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
    breakdown = (raw_quote.get("breakdown") if raw_quote else None) or {}
    outcome = set_outcome.get("outcome")
    if outcome not in _OUTCOMES or outcome == "no_answer":
        outcome = "quoted" if breakdown else "no_quote"
    if outcome == "quoted" and not breakdown:
        outcome = "no_quote"

    out = {"outcome": outcome, **result}
    if outcome == "quoted":
        out["breakdown"] = breakdown
        if breakdown.get("total_cents") is not None:
            out["total_cents"] = breakdown["total_cents"]
        if breakdown.get("eta_minutes") is not None:
            out["eta_minutes"] = breakdown["eta_minutes"]
        if isinstance(breakdown.get("earliest_service"), str) and breakdown["earliest_service"]:
            out["eta_text"] = breakdown["earliest_service"]
    if set_outcome.get("note"):
        out["note"] = set_outcome["note"]
    return out

"""Pre-trip inspection verdict: who passes, and what the driver is told.

Pure on purpose (no Telegram, Gemini or DB imports). The wording is advisory:
this is an AI check, never an official DOT inspection.
"""
from dataclasses import dataclass
from html import escape


@dataclass
class Verdict:
    result: str  # "pass" | "fail"
    failing: list[dict]  # {"label", "reason", "severity"}
    uncaptured: list[str]  # labels of parts nobody could verify
    defect_count: int  # failing + uncaptured, so 0 exactly when result is "pass"
    ai_ran: bool


def pti_verdict(
    items: list[dict],
    mode: str,
    ai_ran: bool,
    required_items: list[dict] | None = None,
) -> Verdict:
    """Fail closed: a part passes only if nothing flags it and it is confirmed.

    ``required_items`` ({"key", "label"}) are the parts the inspection must
    cover; any of them absent from ``items`` counts as unverified.
    """
    if mode not in ("photo", "video"):
        raise ValueError(f"unknown PTI mode: {mode!r}")

    failing: list[dict] = []
    uncaptured: list[str] = []
    for item in items:
        ai = item.get("ai") or {}
        driver_flag = item.get("status") == "defect"
        ai_defect = bool(ai.get("defect"))

        if driver_flag or ai_defect:
            note = item.get("note") if driver_flag else None
            # A clean AI read's description says nothing about the driver's flag.
            seen_by_ai = ai if ai_defect else {}
            failing.append({
                "label": item["label"],
                "reason": note or seen_by_ai.get("description") or "",
                # A human flag is never downgraded by the AI's rating.
                "severity": "major" if driver_flag else ai.get("severity") or "major",
            })
        elif (
            item.get("status") == "skipped"
            or (mode == "photo" and not item.get("photos"))
            # Without an AI run there is only the driver's checklist to go on.
            or (ai_ran and ai.get("matches") is not True)
        ):
            uncaptured.append(item["label"])

    present = {item.get("key") for item in items}
    uncaptured += [r["label"] for r in required_items or [] if r["key"] not in present]
    if not items and not uncaptured:
        uncaptured.append("All inspection parts")

    defect_count = len(failing) + len(uncaptured)
    return Verdict(
        result="fail" if defect_count else "pass",
        failing=failing,
        uncaptured=uncaptured,
        defect_count=defect_count,
        ai_ran=ai_ran,
    )


def _failing_line(part: dict) -> str:
    reason = f" — {escape(part['reason'])}" if part["reason"] else ""
    return f"• {escape(part['label'])}{reason} ({escape(part['severity'])})"


def verdict_body(v: Verdict) -> str:
    """HTML status block; the caller adds the header and report link."""
    unverified = [f"• {escape(label)}" for label in v.uncaptured]

    if v.failing:
        lines = [
            "❌ This inspection won't pass PTI (not DOT-compliant).",
            "Issues found:",
            *[_failing_line(part) for part in v.failing],
        ]
        if unverified:
            lines += ["Also couldn't verify:", *unverified]
    elif unverified:
        lines = [
            "⚠️ Couldn't verify these parts — please redo the inspection and capture:",
            *unverified,
        ]
    elif v.ai_ran:
        lines = ["✅ Passed the AI pre-trip check."]
    else:
        lines = ["✅ Inspection submitted — no issues on the driver's checklist."]

    # Every outcome carries the caveat; it only says "AI review" if one ran.
    if v.ai_ran:
        lines.append("<i>Advisory AI review — not an official DOT inspection.</i>")
    else:
        lines += [
            "(AI check unavailable — reviewed from the driver's checklist only.)",
            "<i>Not an official DOT inspection.</i>",
        ]
    return "\n".join(lines)

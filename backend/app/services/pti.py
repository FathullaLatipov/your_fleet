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


def pti_verdict(items: list[dict], mode: str, ai_ran: bool) -> Verdict:
    """Fail on any driver flag or AI defect (any severity) or unverified part."""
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
                "severity": seen_by_ai.get("severity") or "major",
            })
        elif mode == "photo":
            if item.get("status") == "skipped" or not item.get("photos"):
                uncaptured.append(item["label"])
        elif mode == "video":
            # Without an AI run there is only the driver's checklist to go on.
            if ai_ran and ai.get("matches") is False:
                uncaptured.append(item["label"])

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
    else:
        lines = [
            "✅ Passed the AI pre-trip check.",
            "<i>Advisory AI review — not an official DOT inspection.</i>",
        ]

    if not v.ai_ran:
        lines.append("(AI check unavailable — verdict from the driver's checklist only.)")
    return "\n".join(lines)

"""Trucking and accounting terms callers mix into Uzbek speech.

Taken from WolfCity's operator calls. Providers that support vocabulary biasing
(Gemini customVocabulary, Azure phraseList) get these; the list is kept short
because both providers recommend a few dozen precise terms over long lists.
Company names of callers are deliberately absent: an unknown name must be
transcribed as heard, never "corrected" to a guess.
"""

from voice_service.config import Settings

DEFAULT_TERMS = [
    "factoring",
    "broker",
    "dispatcher",
    "dispatch",
    "owner operator",
    "company driver",
    "team driver",
    "statement",
    "payroll",
    "invoice",
    "submit",
    "follow up",
    "aging",
    "short pay",
    "chargeback",
    "profit and loss",
    "cash flow",
    "balance sheet",
    "down payment",
    "lease",
    "audit",
    "accounting",
    "trucking",
    "truck",
    "trailer",
    "load",
    "load board",
    "RPM",
    "gross",
    "fuel card",
    "ELD",
    "TMS",
    "McLeod",
    "QuickBooks",
    "DataTruck",
    "RTS",
    "Triumph",
    "Amazon Relay",
    "MC",
    "DOT",
    "1099",
    "tax return",
    "WolfCity Finance",
]


def vocabulary(settings: Settings) -> list[str]:
    """STT_VOCABULARY when set, otherwise the built-in list, without duplicates."""
    terms = settings.stt_vocabulary or DEFAULT_TERMS
    seen: set[str] = set()
    out = []
    for term in terms:
        key = term.strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(term.strip())
    return out

"""Which of the call languages (uz/en) a line of the agent's reply is in.

The model follows the caller into the other language; the call then follows the model:
STT and voice switch to it. Word lists, not a model: a sentence counts only when it
clearly leans one way, so names and trucking terms ("factoring", "TMS") decide nothing.
"""

import re

_WORD = re.compile(r"[a-zA-Z'ʻ‘’]+")
# o' / g' inside a word (bo'ladi, yo'q, to'rt); English contractions (who's, I'm) excluded.
_UZ_MARK = re.compile(r"[og]['ʻ‘’](?!(?:s|d|ll|re|ve|m|t)\b)[a-z]", re.IGNORECASE)
UZ = set(
    """
    va siz sizga sizning biz bizning men bu shu ham uchun bilan qanday nechta rahmat
    yaxshi bor yo'q kerak bo'ladi bo'lsa qilamiz qiling aytib hozir keyin ekan mumkin
    xo'p albatta trak traklar narx oyiga dollar uchrashuv aka opa kuningiz assalomu
    alaykum tushunarli ma'lumot xizmat xizmatimiz
""".split()
)
EN = set(
    """
    the and you your we our is are to for of how many do does have what that this with
    can would great thanks thank sure trucks right now it a an in on i i'm we'll per
    month free audit call back sorry
""".split()
)


def detect_language(text: str) -> str | None:
    """Returns "uz", "en", or None when the text doesn't clearly lean one way."""
    words = [
        w.lower().replace("ʻ", "'").replace("‘", "'").replace("’", "'") for w in _WORD.findall(text)
    ]
    if len(words) < 3:
        return None
    uz = sum(w in UZ for w in words) + 2 * len(_UZ_MARK.findall(text))
    en = sum(w in EN for w in words)
    if uz >= 2 and uz >= 2 * en:
        return "uz"
    if en >= 3 and en >= 3 * uz:
        return "en"
    return None

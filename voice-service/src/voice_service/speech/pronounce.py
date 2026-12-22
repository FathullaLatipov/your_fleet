"""Spelling fixes applied only to the text sent to TTS (the transcript keeps the original).

ElevenLabs read "AQSh" letter by letter ("a-q-s-h"); in Uzbek it is one word. "Aqsh"
still came out as "a-kus-h"; "Aksh" was heard back (Azure STT) as one word "AQ-sh", so
that spelling is sent. Matched as a word start, so suffixes ride along: "AQShdagi" ->
"Akshdagi".
"""

import re

# language -> [(pattern, replacement)]
FIXES: dict[str, list[tuple[re.Pattern, str]]] = {
    "uz": [
        (re.compile(r"\baqsh", re.IGNORECASE), "Aksh"),
        # "Rahmatli" is said of a deceased person; the agent only ever means "thanks".
        (re.compile(r"\b(r)ahmatli\b", re.IGNORECASE), r"\1ahmat"),
        # "Aziz aka" was sometimes read as "Aziz a-k-a" (the English "a.k.a."). Joined to
        # the name, as Uzbeks also write it, it is no longer a word of its own to expand.
        (re.compile(r"\b([A-ZÀ-Ý][\w'ʻ’]*) aka\b"), r"\1aka"),
    ],
}


def for_tts(text: str, language: str) -> str:
    for pattern, replacement in FIXES.get(language, []):
        text = pattern.sub(replacement, text)
    return text
